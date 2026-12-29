"""Capability HTTP routes that retain the verified file throughout the response."""

from __future__ import annotations

import hashlib
import json
import re
from asyncio import Semaphore
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, MutableMapping
from contextlib import nullcontext
from os import stat_result
from pathlib import Path
from secrets import token_hex
from typing import Any, override

from core.attachments import AttachmentError, AttachmentRecord
from core.utils.canonical_file import VerifiedFile
from core.utils.file_status import file_revision, is_file_strict
from core.utils.workers import BoundedWorkerPool, OwnerWorkerPools, settle_before_cancelling
from server._http_dependencies import (
    FastAPIType,
    FileResponse,
    HTTPException,
    RedirectResponse,
    Request,
    Response,
)
from server._image_previews import preview_width, requested_etags, signed_file_preview
from server._request_bodies import until_disconnect
from server._response_encoding import (
    ContentCoding,
    encoded_chunks,
    encoded_response,
    encoding_refused,
    negotiate_encoding,
)
from server._ssh_delivery import open_ssh_file, ssh_capacity
from server.access import scope_principal
from server.file_delivery import (
    ACTIVE_DOCUMENT_TYPES,
    EXTENSION_ASSET_URL_PREFIX,
    FILE_URL_PREFIX,
    PREVIEW_URL_PREFIX,
    DeliveredFile,
    FileDelivery,
    OpenedFile,
    document_csp,
    open_attachment_blob,
)

type Send = Callable[[MutableMapping[str, Any]], Awaitable[None]]

_COMPRESSIBLE_TYPES = {"application/javascript", "application/json", "image/svg+xml"}
_COMPRESSION_CHUNK_SIZE = 256 * 1024
_BUILT_ASSET_CACHE = "private, max-age=31536000, immutable"
_ATTACHMENT_READERS = OwnerWorkerPools[Path](name="attachment-download", max_workers=1)


def _file_actor(scope: Mapping[str, Any]) -> str | None:
    principal = scope_principal(scope)
    return principal.actor if principal is not None else None


class _CapabilityResponse(Response):  # type: ignore[misc]
    """Keep a file owned from worker admission until the ASGI response settles."""

    def __init__(
        self,
        workers: BoundedWorkerPool,
        prepare: Callable[[_CapabilityResponse], Awaitable[Response]],
        *,
        capacity: Semaphore | None = None,
    ) -> None:
        super().__init__()
        self.workers = workers
        self._prepare = prepare
        self._capacity = capacity
        self._opened: OpenedFile | None = None

    async def open_file[Opened: OpenedFile | None](
        self, opener: Callable[..., Opened], *args: object
    ) -> Opened:
        def acquire() -> Opened:
            # Run records the result here even if cancellation prevents the
            # awaiting task from receiving it after the worker settles.
            opened = opener(*args)
            self._opened = opened
            return opened

        return await self.workers.run(acquire)

    @override
    async def __call__(self, scope: Any, receive: Any, send: Send) -> None:
        # ASGI servers can silently discard sends after a disconnect. Stop
        # reading the file and release any SSH transport even in that case.
        try:
            await until_disconnect(Request(scope, receive), self._serve(scope, receive, send))
        except HTTPException as exc:
            if exc.status_code != 499:
                raise

    async def _serve(self, scope: Any, receive: Any, send: Send) -> None:
        async with self._capacity or nullcontext():
            try:
                response = await self._prepare(self)
                await response(scope, receive, send)
            finally:
                if self._opened is not None:
                    await settle_before_cancelling(self.workers.run(self._opened.close))


class _UnavailablePath:
    """Keep inherited response code from opening or exposing a pathname."""

    def __fspath__(self) -> str:
        raise RuntimeError("Capability responses require their verified file handle")

    @override
    def __str__(self) -> str:
        return "<verified file handle>"


class RangedFileResponse(FileResponse):  # type: ignore[misc]
    """Validate byte positions before Starlette merges and serves the ranges."""

    @classmethod
    @override
    def _parse_ranges(cls, range_: str, file_size: int) -> list[tuple[int, int]]:
        # HTTP has no digit limit. Compare decimal spellings before bounding
        # positions too large for the file (and possibly for Python's int()).
        size = str(file_size)
        normalized = []
        for member in range_.split(","):
            member = member.strip(" \t")
            if not member:
                continue
            if not re.fullmatch(r"[0-9]+-[0-9]*|-[0-9]+", member):
                return []
            first, last = member.split("-")
            if first:
                first = first.lstrip("0") or "0"
            if last:
                last = last.lstrip("0") or "0"
            if last and (len(first), first) > (len(last), last):
                return []
            normalized.append("-".join(size if len(n) > len(size) else n for n in (first, last)))

        ranges: list[tuple[int, int]] = super()._parse_ranges(",".join(normalized), file_size)
        # Older Starlette releases use a negative start for overlong suffixes.
        # Keep a wholly unsatisfiable list intact for Starlette's 416 response.
        return [(max(0, start), end) for start, end in ranges if start < file_size] or ranges


class _HandleFileResponse(RangedFileResponse):
    """Reuse FileResponse's HTTP semantics while replacing its pathname reads."""

    def __init__(
        self,
        opened: OpenedFile,
        workers: BoundedWorkerPool,
        *,
        headers: Mapping[str, str],
        filename: str | None = None,
        disposition: str = "attachment",
        compress: ContentCoding | None = None,
    ) -> None:
        self._workers = workers
        self._handle: VerifiedFile = opened.handle
        self._compress = compress
        super().__init__(
            _UnavailablePath(),
            headers=headers,
            media_type=opened.presentation.media_type,
            filename=filename,
            stat_result=opened.handle.status,
            content_disposition_type=disposition,
        )
        # Starlette's size and mtime can survive an atomic save. The opened
        # file's identity must change the validator even when both match.
        if self._handle.status.st_ino:
            revision = repr(file_revision(self._handle.status)).encode("ascii")
            self.headers["ETag"] = f'"{hashlib.sha256(revision).hexdigest()}"'
        if opened.precompressed:
            self.headers["Content-Encoding"] = "gzip"
        if compress is not None:
            self.headers["Content-Encoding"] = compress
            self.headers["ETag"] = f'W/"{self.headers["etag"][1:-1]}-{compress}"'
            del self.headers["content-length"]
        elif not self._handle.status.st_ino:
            # SFTP supplies size and whole-second timestamps, no file ID.
            self.headers["ETag"] = "W/" + self.headers["etag"]
        if "Content-Encoding" in self.headers:
            del self.headers["accept-ranges"]

    @override
    def _should_use_range(self, http_if_range: str) -> bool:
        # Neither a weak tag nor a date can distinguish saves in one second.
        return http_if_range.startswith('"') and http_if_range == self.headers["etag"]

    @override
    async def _handle_simple(self, send: Send, send_header_only: bool, send_pathsend: bool) -> None:
        await send(
            {"type": "http.response.start", "status": self.status_code, "headers": self.raw_headers}
        )
        size = self._handle.status.st_size
        if self._compress is not None and not send_header_only:
            chunks = self._file_chunks(0, size, _COMPRESSION_CHUNK_SIZE)
            async for chunk in encoded_chunks(self._compress, chunks):
                await self._send_body(send, chunk, more=True)
            await self._send_body(send, b"")
        else:
            await self._send_file(send, 0, size if not send_header_only else 0)

    @override
    async def _handle_single_range(
        self, send: Send, start: int, end: int, file_size: int, send_header_only: bool
    ) -> None:
        await self._start_range(
            send,
            {
                b"content-range": f"bytes {start}-{end - 1}/{file_size}".encode("ascii"),
                b"content-length": str(end - start).encode("ascii"),
            },
        )
        await self._send_file(send, start, start if send_header_only else end)

    @override
    async def _handle_multiple_ranges(
        self, send: Send, ranges: list[tuple[int, int]], file_size: int, send_header_only: bool
    ) -> None:
        boundary = token_hex(13)
        size, part_header = self.generate_multipart(
            ranges, boundary, file_size, self.headers["content-type"]
        )
        await self._start_range(
            send,
            {
                b"content-type": f"multipart/byteranges; boundary={boundary}".encode("ascii"),
                b"content-length": str(size).encode("ascii"),
            },
        )
        if send_header_only:
            await self._send_body(send, b"")
            return
        for start, end in ranges:
            await self._send_body(send, part_header(start, end), more=True)
            await self._send_file(send, start, end, more=True)
            await self._send_body(send, b"\r\n", more=True)
        await self._send_body(send, f"--{boundary}--".encode("ascii"))

    async def _start_range(self, send: Send, changes: dict[bytes, bytes]) -> None:
        headers = [(key, value) for key, value in self.raw_headers if key not in changes]
        headers.extend(changes.items())
        await send({"type": "http.response.start", "status": 206, "headers": headers})

    async def _send_file(self, send: Send, start: int, end: int, *, more: bool = False) -> None:
        if start == end and not more:
            await self._send_body(send, b"")
        async for chunk in self._file_chunks(start, end, self.chunk_size):
            start += len(chunk)
            await self._send_body(send, chunk, more=more or start < end)

    async def _file_chunks(self, start: int, end: int, chunk_size: int) -> AsyncIterator[bytes]:
        while start < end:
            chunk = await self._workers.run(self._handle.read, start, min(chunk_size, end - start))
            if not chunk:
                raise OSError("The capability file was truncated while it was being served")
            start += len(chunk)
            yield chunk

    @staticmethod
    async def _send_body(send: Send, content: bytes, *, more: bool = False) -> None:
        await send({"type": "http.response.body", "body": content, "more_body": more})


def attachment_response(
    record: AttachmentRecord, status: stat_result, headers: dict[str, str]
) -> Response:
    """Stream the original attachment using the same verified handle for every range."""
    path = Path(record.file_path)
    inline = record.media_type != "application/octet-stream"

    def open_original() -> OpenedFile:
        return OpenedFile(
            DeliveredFile(path, record.media_type, inline),
            open_attachment_blob(path, file_revision(status)),
        )

    async def prepare(resource: _CapabilityResponse) -> Response:
        try:
            opened = await resource.open_file(open_original)
        except AttachmentError as exc:
            raise HTTPException(
                status_code=404,
                detail="Attachment is unavailable",
                headers={"Cache-Control": "no-store"},
            ) from exc
        response = _HandleFileResponse(
            opened,
            resource.workers,
            headers=headers,
            filename=record.filename,
            disposition="inline" if inline else "attachment",
        )
        # Attachment validators also include sidecar metadata and the representation.
        response.headers["ETag"] = headers["ETag"]
        return response

    return _CapabilityResponse(_ATTACHMENT_READERS.for_owner(path), prepare)


def _negotiated_file_response(
    request: Request,
    opened: OpenedFile,
    workers: BoundedWorkerPool,
    *,
    headers: dict[str, str],
    filename: str | None = None,
    disposition: str = "attachment",
) -> Response:
    media_type = opened.presentation.media_type
    negotiable = media_type.startswith("text/") or media_type in _COMPRESSIBLE_TYPES
    compress = None
    if negotiable:
        encoding = negotiate_encoding(request)
        if encoding is None:
            return encoding_refused(headers)
        compress = encoding.for_size(opened.handle.status.st_size)
    response = _HandleFileResponse(
        opened,
        workers,
        headers=headers,
        filename=filename,
        disposition=disposition,
        compress=compress,
    )
    if negotiable:
        response.headers.add_vary_header("Accept-Encoding")
    return response


async def _image_preview_response(
    request: Request,
    opened: OpenedFile,
    workers: BoundedWorkerPool,
    width: int,
) -> Response:
    headers = opened.presentation.response_headers
    if "range" in request.headers:
        original = request.url.remove_query_params("w")
        location = original.path
        if original.query:
            location += f"?{original.query}"
        return RedirectResponse(location, headers=headers)
    preview = await signed_file_preview(opened, workers, width)
    if preview is None:
        return Response(status_code=204, headers=headers)
    headers.update({"Cache-Control": "private, no-cache", "ETag": preview.etag})
    tags = requested_etags(request)
    if preview.etag in tags or "*" in tags:
        return Response(status_code=304, headers=headers)
    headers["Content-Disposition"] = "inline"
    return Response(preview.data, media_type="image/webp", headers=headers)


def register_file_routes(app: FastAPIType) -> None:
    @app.get("/api/files/{token}")
    async def get_assistant_file(request: Request, token: str, download: bool = False) -> Response:
        delivery: FileDelivery = request.app.state.file_delivery
        width = preview_width(request)
        ssh = delivery.ssh_claims(token) is not None
        workers = delivery.workers_for(FILE_URL_PREFIX + token)

        async def prepare(resource: _CapabilityResponse) -> Response:
            opened = (
                await resource.open_file(open_ssh_file, delivery, token)
                if ssh
                else await resource.open_file(delivery.open_original, token)
            )
            if opened is None:
                raise HTTPException(status_code=404, headers={"Cache-Control": "no-store"})
            if width is not None and not download:
                return await _image_preview_response(request, opened, resource.workers, width)
            delivered = opened.presentation
            single_file = ssh or opened.download_name is not None
            if delivered.media_type == "text/html" and not download and not single_file:
                try:
                    preview = await resource.workers.run(delivery.preview_for_html, delivered.path)
                    preview = delivery.bind_payload(
                        preview,
                        _file_actor(request.scope),
                        expires_at=request.scope.get("vbot.capability_expires_at"),
                    )
                except (ValueError, OSError) as exc:
                    raise HTTPException(status_code=404) from exc
                return RedirectResponse(
                    preview["url"],
                    headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
                )
            headers = delivered.response_headers
            if single_file and delivered.media_type in ACTIVE_DOCUMENT_TYPES:
                headers["Content-Security-Policy"] = document_csp(external_resources=False)
            return _negotiated_file_response(
                request,
                opened,
                resource.workers,
                filename=opened.download_name or delivered.path.name,
                disposition="inline" if delivered.inline and not download else "attachment",
                headers=headers,
            )

        return _CapabilityResponse(
            workers, prepare, capacity=ssh_capacity(workers) if ssh else None
        )

    @app.get("/api/preview-assets/{token}/.revision")
    async def get_preview_revision(request: Request, token: str) -> Response:
        delivery: FileDelivery = request.app.state.file_delivery
        try:
            revision = await delivery.workers_for(PREVIEW_URL_PREFIX + token).run(
                delivery.preview_revision, token
            )
        except (ValueError, OSError) as exc:
            raise HTTPException(status_code=404) from exc
        return Response(
            json.dumps({"revision": revision}),
            media_type="application/json",
            headers=delivery.preview_headers(str(request.base_url), token),
        )

    @app.api_route("/api/preview-assets/{token}/{asset_path:path}", methods=["GET", "HEAD"])
    async def get_preview_asset(request: Request, token: str, asset_path: str) -> Response:
        delivery: FileDelivery = request.app.state.file_delivery
        base_url = str(request.base_url)

        async def prepare(resource: _CapabilityResponse) -> Response:
            try:
                opened = await resource.open_file(delivery.open_preview_file, token, asset_path)
                delivered = opened.presentation
                headers = delivery.preview_headers(base_url, token)
                if (
                    delivered.path.name == "index.html"
                    and asset_path
                    and not asset_path.endswith("/")
                    and asset_path.rsplit("/", 1)[-1] != "index.html"
                ):
                    return RedirectResponse(
                        str(request.url.replace(path=request.url.path + "/")), headers=headers
                    )
                if delivered.media_type == "text/html":
                    headers["Content-Disposition"] = "inline"
                    encoding = negotiate_encoding(request)
                    if encoding is None:
                        return encoding_refused(headers)
                    content = await resource.workers.run(
                        delivery.preview_html,
                        opened.handle,
                        token,
                    )
                    return await encoded_response(
                        content,
                        encoding=encoding,
                        media_type="text/html",
                        headers=headers,
                        workers=resource.workers,
                    )
                return _negotiated_file_response(request, opened, resource.workers, headers=headers)
            except ValueError, OSError:
                content, headers = await resource.workers.run(
                    delivery.preview_unavailable, base_url, token
                )
                return Response(
                    content,
                    status_code=404,
                    media_type="text/html",
                    headers=headers,
                )

        return _CapabilityResponse(delivery.workers_for(PREVIEW_URL_PREFIX + token), prepare)

    @app.api_route("/api/extension-assets/{token}/{asset_path:path}", methods=["GET", "HEAD"])
    async def get_extension_asset(request: Request, token: str, asset_path: str) -> Response:
        delivery: FileDelivery = request.app.state.file_delivery

        async def prepare(resource: _CapabilityResponse) -> Response:
            from core.extensions import ExtensionRegistrationIdentity

            try:
                claims = await resource.workers.run(delivery.extension_page_claims, token)
                identity = ExtensionRegistrationIdentity(claims["extension"], claims["epoch"])
                registry = request.app.state.runtime.extensions
                if registry is None or not registry.is_registration_current(identity):
                    raise ValueError("Extension page is unavailable")
                page = registry.current_page(identity, claims["page"])
                if (
                    page is None
                    or page[1].parent != Path(claims["root"])
                    or not await resource.workers.run(is_file_strict, page[1])
                ):
                    raise ValueError("Extension page is unavailable")
                hashed = delivery.is_hashed_extension_asset(asset_path)
                encoding = negotiate_encoding(request, ("gzip",)) if hashed else None
                opened = await resource.open_file(
                    delivery.open_extension_asset,
                    token,
                    asset_path,
                    encoding is not None and encoding.coding == "gzip",
                )
                if (
                    request.app.state.runtime.extensions is not registry
                    or not registry.is_registration_current(identity)
                ):
                    raise ValueError("Extension page is unavailable")
                headers = delivery.extension_page_headers(str(request.base_url), token)
                if hashed:
                    if encoding is None or (
                        not encoding.accepts_identity and not opened.precompressed
                    ):
                        return encoding_refused(headers)
                    headers["Cache-Control"] = _BUILT_ASSET_CACHE
                response = _HandleFileResponse(opened, resource.workers, headers=headers)
                if hashed:
                    response.headers.add_vary_header("Accept-Encoding")
                return response
            except OSError, ValueError, KeyError:
                return Response(status_code=404)

        return _CapabilityResponse(
            delivery.workers_for(EXTENSION_ASSET_URL_PREFIX + token), prepare
        )

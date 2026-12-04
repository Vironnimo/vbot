"""Attachment and Skill archive HTTP transfer routes."""

from __future__ import annotations

import hashlib
import logging
from typing import Any, cast

from core.attachments.attachments import (
    AttachmentError,
    AttachmentNotFoundError,
    AttachmentStore,
    AttachmentTooLargeError,
    AttachmentTypeNotAllowedError,
)
from core.skills import SKILL_ARCHIVE_MAX_BYTES
from server._attachment_previews import attachment_preview
from server._http_dependencies import (
    FastAPIType,
    FileResponse,
    HTTPException,
    RedirectResponse,
    Request,
    Response,
)
from server._request_bodies import (
    _parse_upload_file_with_limit,
    _read_upload_file_with_limit,
    until_disconnect,
)
from server.file_delivery import _file_revision
from server.rpc.errors import RpcError
from server.rpc.skill_methods import install_skill_upload

JsonObject = dict[str, Any]
_PREVIEW_WIDTHS = {"320": 320, "640": 640}
_REVALIDATE = "private, no-cache"
_NO_STORE = {"Cache-Control": "no-store"}


def register_upload_routes(app: FastAPIType) -> None:
    @app.post("/api/skills/install")
    async def upload_skill(request: Request) -> JsonObject:
        params: JsonObject = dict(request.query_params)
        if set(params) - {
            "scope",
            "path",
            "replace",
            "dry_run",
            "return_choices",
            "expected_sha256",
        }:
            raise HTTPException(status_code=422, detail="Unsupported Skill upload parameters")
        for key in ("replace", "dry_run", "return_choices"):
            if key in params:
                if params[key] not in {"true", "false"}:
                    raise HTTPException(status_code=422, detail=f"{key} must be true or false")
                params[key] = params[key] == "true"
        file = await _parse_upload_file_with_limit(
            request, max_size_bytes=SKILL_ARCHIVE_MAX_BYTES, upload_kind="Skill archive"
        )
        try:
            data = await _read_upload_file_with_limit(
                file, max_size_bytes=SKILL_ARCHIVE_MAX_BYTES, upload_kind="Skill archive"
            )
            return await install_skill_upload(
                request.app.state, params, data=data, filename=file.filename or "upload.skill"
            )
        except RpcError as error:
            raise HTTPException(status_code=400, detail=error.message) from error
        finally:
            await file.close()

    @app.post("/api/upload")
    async def upload_attachment(request: Request) -> JsonObject:
        attachment_store = request.app.state.runtime.attachment_store
        with request.app.state.media_transfers.receiving(request, "attachment") as transfer:
            file = await _parse_upload_file_with_limit(
                request,
                max_size_bytes=attachment_store.max_size_bytes,
                upload_kind="Attachment",
            )
            filename = file.filename or "upload"
            try:
                data = await _read_upload_file_with_limit(
                    file,
                    max_size_bytes=attachment_store.max_size_bytes,
                    upload_kind="Attachment",
                )
            finally:
                await file.close()

        async def store() -> JsonObject:
            try:
                record = await attachment_store.store_async(filename, data)
            except AttachmentTooLargeError as exc:
                raise HTTPException(status_code=413, detail=str(exc)) from exc
            except AttachmentTypeNotAllowedError as exc:
                raise HTTPException(status_code=415, detail=str(exc)) from exc
            return {
                "attachment_id": record.id,
                "filename": record.filename,
                "media_type": record.media_type,
                "size_bytes": record.size_bytes,
            }

        if transfer is None:
            return await store()
        transfer.start(store)
        return cast(JsonObject, await until_disconnect(request, transfer.result()))

    @app.get("/api/attachments/{attachment_id}")
    async def get_attachment(request: Request, attachment_id: str) -> Response:
        widths = request.query_params.getlist("w")
        width = None
        if widths:
            if len(widths) != 1 or widths[0] not in _PREVIEW_WIDTHS:
                raise HTTPException(
                    status_code=422, detail="Invalid attachment preview width", headers=_NO_STORE
                )
            width = _PREVIEW_WIDTHS[widths[0]]

        attachment_store: AttachmentStore = request.app.state.runtime.attachment_store
        try:
            record, status = await attachment_store.get_for_download(attachment_id)
            # Also distinguishes a new blob at the same path and separates the
            # representations before any preview decoding. Bump the variant
            # version when its encoding policy changes.
            variant = "original" if width is None else f"webp-1:{width}"
            revision = (
                record.id,
                record.stored_at,
                record.filename,
                record.media_type,
                _file_revision(status),
                variant,
            )
            etag = '"' + hashlib.sha256(repr(revision).encode()).hexdigest() + '"'
            headers = {"Cache-Control": _REVALIDATE, "ETag": etag}
            requested_tags = {
                tag.strip().removeprefix("W/")
                for tags in request.headers.getlist("if-none-match")
                for tag in tags.split(",")
            }
            if etag in requested_tags:
                return Response(status_code=304, headers=headers)
            data = None
            if width is not None:
                data = await attachment_preview(record, status, width)
                if data is None:
                    # Every fallback shares the original's browser cache entry.
                    original = request.url_for("get_attachment", attachment_id=record.id)
                    return RedirectResponse(original.path, headers=_NO_STORE)
            if "*" in requested_tags:
                return Response(status_code=304, headers=headers)
            if data is not None:
                return Response(
                    data,
                    media_type="image/webp",
                    headers={**headers, "Content-Disposition": "inline"},
                )
        except AttachmentNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc), headers=_NO_STORE) from exc
        except AttachmentError as exc:
            # Unreadable stored metadata is an expected storage failure: report the
            # attachment as unavailable without exposing its internal path.
            logging.getLogger("vbot.server.app").warning(
                "Attachment is unavailable (attachment=%s): %s", attachment_id, exc
            )
            raise HTTPException(
                status_code=404, detail="Attachment is unavailable", headers=_NO_STORE
            ) from exc
        return FileResponse(
            record.file_path,
            media_type=record.media_type,
            filename=record.filename,
            stat_result=status,
            headers=headers,
            content_disposition_type="inline",
        )

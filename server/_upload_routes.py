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
)
from core.skills import SKILL_ARCHIVE_MAX_BYTES
from core.utils.file_status import file_revision
from server._http_dependencies import (
    FastAPIType,
    FileResponse,
    HTTPException,
    RedirectResponse,
    Request,
    Response,
)
from server._image_previews import attachment_preview, preview_width, requested_etags
from server._request_bodies import (
    _parse_upload_file_with_limit,
    _read_upload_file_with_limit,
    until_disconnect,
)
from server.rpc.errors import RpcError
from server.rpc.skill_methods import install_skill_upload

JsonObject = dict[str, Any]
_REVALIDATE = "private, no-cache"
_NO_STORE = {"Cache-Control": "no-store"}


def register_upload_routes(app: FastAPIType) -> None:
    @app.post("/api/skills/install")
    async def upload_skill(request: Request, response: Response) -> JsonObject:
        params: JsonObject = dict(request.query_params)
        if set(params) - {
            "scope",
            "path",
            "replace",
            "dry_run",
            "return_choices",
            "expected_sha256",
            "expected_incarnation",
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
            response.status_code = 400
            refusal: JsonObject = {"detail": error.message}
            if error.data is not None:
                refusal["data"] = error.data
            return refusal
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
    async def get_attachment(
        request: Request, attachment_id: str, fallback: bool = True
    ) -> Response:
        width = preview_width(request)
        if not fallback and width is None:
            raise HTTPException(
                status_code=422, detail="A preview width is required", headers=_NO_STORE
            )
        attachment_store: AttachmentStore = request.app.state.runtime.attachment_store
        try:
            record, status = await attachment_store.get_for_download(attachment_id)
            if not fallback and "range" in request.headers:
                return _attachment_original_redirect(request, record.id)
            # Also distinguishes a new blob at the same path and separates the
            # representations before any preview decoding. Bump the variant
            # version when its encoding policy changes.
            variant = "original" if width is None else f"webp-1:{width}"
            if not fallback:
                variant += ":bounded"
            revision = (
                record.id,
                record.stored_at,
                record.filename,
                record.media_type,
                file_revision(status),
                variant,
            )
            etag = '"' + hashlib.sha256(repr(revision).encode()).hexdigest() + '"'
            headers = {
                "Cache-Control": _REVALIDATE,
                "ETag": etag,
                "X-Content-Type-Options": "nosniff",
            }
            requested_tags = requested_etags(request)
            if etag in requested_tags:
                return Response(status_code=304, headers=headers)
            data = None
            if width is not None:
                data = await attachment_preview(record, status, width, bounded=not fallback)
                if data is None:
                    if not fallback:
                        return Response(status_code=204, headers=_NO_STORE)
                    return _attachment_original_redirect(request, record.id)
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
            content_disposition_type=(
                "attachment" if record.media_type == "application/octet-stream" else "inline"
            ),
        )


def _attachment_original_redirect(request: Request, attachment_id: str) -> Response:
    original = request.url_for("get_attachment", attachment_id=attachment_id)
    return RedirectResponse(original.path, headers=_NO_STORE)

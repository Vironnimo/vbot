"""The Agent widget route: one widget's document by capability."""

from __future__ import annotations

from core.tools import builtin_payload_owner
from core.tools.show_widget import (
    SHOW_WIDGET_TOOL_NAME,
    WIDGET_PAYLOAD_CODE,
    WIDGET_PAYLOAD_TITLE,
)
from core.utils.workers import BoundedWorkerPool
from server._http_dependencies import FastAPIType, Request, Response
from server._response_encoding import encoded_response, encoding_refused, negotiate_encoding
from server.file_delivery import WIDGET_URL_PREFIX
from server.widget_document import unavailable_widget_document, widget_document

_WIDGET_OWNER = builtin_payload_owner(SHOW_WIDGET_TOOL_NAME)


def register_widget_routes(app: FastAPIType) -> None:
    document_workers = BoundedWorkerPool(name="widget-document", max_workers=2, daemon=True)

    @app.get(WIDGET_URL_PREFIX + "{token}")
    async def get_widget(request: Request, token: str) -> Response:
        """Serve a widget while a Session keeps it; it can reach nothing on the server."""
        delivery = request.app.state.file_delivery
        headers = delivery.widget_headers()
        widget_id = delivery.widget_id(token)
        payload = (
            None
            if widget_id is None
            else await request.app.state.runtime.chat_sessions.tool_result_payload_by_id_async(
                widget_id, owner_name=_WIDGET_OWNER
            )
        )
        if (
            not isinstance(payload, dict)
            or not isinstance(payload.get(WIDGET_PAYLOAD_TITLE), str)
            or not isinstance(payload.get(WIDGET_PAYLOAD_CODE), str)
        ):
            return Response(
                unavailable_widget_document(),
                status_code=404,
                media_type="text/html",
                headers=headers,
            )
        components = payload.get("runtime_version") == 2
        inline_libraries = ":" in (request.url.hostname or "")
        if components:
            headers = delivery.widget_headers(
                widget_assets=""
                if inline_libraries
                else str(request.base_url).rstrip("/") + "/assets/widgets/"
            )
        encoding = negotiate_encoding(request)
        if encoding is None:
            return encoding_refused(headers)
        document = await document_workers.run(
            widget_document,
            payload[WIDGET_PAYLOAD_TITLE],
            payload[WIDGET_PAYLOAD_CODE],
            components=components,
            inline_libraries=inline_libraries,
        )
        return await encoded_response(
            document,
            encoding=encoding,
            media_type="text/html",
            headers=headers,
            workers=document_workers,
        )

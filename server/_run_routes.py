"""Run event and timeline routes for Accessors and registered Extension pages."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import aclosing
from typing import Any, cast

from core.extensions.extensions import ExtensionUnavailableError
from core.runs import RunNotFoundError
from server._app_lifecycle import _app_chat_runs
from server._file_routes import _file_actor
from server._http_dependencies import (
    FastAPIType,
    HTTPException,
    Request,
    StreamingResponse,
)
from server._streams import (
    _replay_after_sequence,
    _RunStreamingResponse,
    _sse_run_events,
)

JsonObject = dict[str, Any]


def register_run_routes(app: FastAPIType) -> None:
    @app.get("/api/runs/{run_id}/events")
    async def run_events(
        request: Request, run_id: str, compact_deltas: bool = False
    ) -> StreamingResponse:
        chat_runs = _app_chat_runs(request.app.state)
        try:
            run = chat_runs.get(run_id)
        except RunNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        after_sequence = _replay_after_sequence(request)
        return _RunStreamingResponse(
            _sse_run_events(
                run,
                after_sequence=after_sequence,
                shutdown_event=request.app.state.shutdown_event,
                file_delivery=request.app.state.file_delivery,
                file_actor=_file_actor(request.scope),
                compact_deltas=compact_deltas,
            ),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                # Prevent reverse proxies (e.g. nginx) from buffering the
                # incremental Run timeline into one late flush.
                "X-Accel-Buffering": "no",
            },
        )

    @app.get("/api/runs/{run_id}/timeline")
    async def run_timeline(
        request: Request, run_id: str, child_limit: int = 0
    ) -> StreamingResponse:
        from server.timeline import TimelineStreamingResponse, sse_timeline

        if not 0 <= child_limit <= 200:
            raise HTTPException(status_code=400, detail="child_limit must be between 0 and 200")

        try:
            run = _app_chat_runs(request.app.state).get(run_id)
        except RunNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return TimelineStreamingResponse(
            sse_timeline(
                request.app.state,
                run,
                shutdown_event=request.app.state.shutdown_event,
                child_limit=child_limit,
                file_actor=_file_actor(request.scope),
            ),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/extension-runs/{token}/events")
    @app.get("/api/extension-runs/{token}/timeline")
    async def extension_run_events(
        request: Request, token: str, child_limit: int = 0
    ) -> StreamingResponse:
        """Stream only a Run still owned by the page identity in its capability."""
        if not 0 <= child_limit <= 200:
            raise HTTPException(status_code=400, detail="child_limit must be between 0 and 200")
        delivery = request.app.state.file_delivery
        try:
            claims = delivery.extension_run_claims(token)
            registry = request.app.state.runtime.extensions
            if registry is None:
                raise ValueError("Extension Run is unavailable")
            identity, page = _current_extension_page(registry, claims)
            if identity is None or page is None:
                raise ValueError("Extension Run is unavailable")
            host = registry.host_for(identity)
            temporary_agents = host.temporary_agents
            if temporary_agents is None:
                raise ValueError("Extension Run is unavailable")
            inspection = await temporary_agents.owned_run(claims["group_id"], claims["run_id"])
            # The checked host may be retired while awaiting durable ownership.
            # Re-resolve page and owner before exposing the SSE iterator; the
            # durable inspection stays valid while that registration still owns it.
            if request.app.state.runtime.extensions is not registry:
                raise ValueError("Extension Run is unavailable")
            verified_identity, page = _current_extension_page(registry, claims)
            if (
                verified_identity != identity
                or page is None
                or registry.host_for(identity).temporary_agents is None
            ):
                raise ValueError("Extension Run is unavailable")
            if inspection.run is None:
                raise ValueError("Extension Run is not live")
        except KeyError, ValueError, ExtensionUnavailableError:
            raise HTTPException(status_code=404, detail="Extension Run is unavailable") from None

        async def current_events(events: AsyncGenerator[str]) -> AsyncGenerator[str]:
            async with aclosing(events) as stream:
                async for chunk in stream:
                    # Both projections may await History or file capabilities.
                    # Retire their stream before exposing any subsequent chunk.
                    try:
                        current = (
                            request.app.state.runtime.extensions is registry
                            and registry.current_page(identity, claims["page"]) is not None
                            and registry.host_for(identity).temporary_agents is not None
                        )
                    except KeyError, ValueError, ExtensionUnavailableError:
                        break
                    if not current:
                        break
                    yield chunk

        if request.url.path.endswith("/timeline"):
            from server.timeline import TimelineStreamingResponse, sse_timeline

            return TimelineStreamingResponse(
                current_events(
                    sse_timeline(
                        request.app.state,
                        inspection.run,
                        shutdown_event=request.app.state.shutdown_event,
                        include_file_urls=True,
                        child_limit=child_limit,
                        file_actor=_file_actor(request.scope),
                        file_expires_at=request.scope.get("vbot.capability_expires_at"),
                    )
                ),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )
        return _RunStreamingResponse(
            current_events(
                _sse_run_events(
                    inspection.run,
                    after_sequence=claims["after_sequence"],
                    shutdown_event=request.app.state.shutdown_event,
                    file_delivery=delivery,
                    include_file_urls=True,
                    file_actor=_file_actor(request.scope),
                    file_expires_at=request.scope.get("vbot.capability_expires_at"),
                )
            ),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )


def _current_extension_page(registry: Any, claims: JsonObject) -> tuple[Any | None, Any | None]:
    """Resolve the exact current page identity carried by a Run capability.

    Reads only registry memory, so it runs on the Event Loop.
    """
    from core.extensions import ExtensionRegistrationIdentity

    extension = claims.get("extension")
    page = claims.get("page")
    epoch = claims.get("epoch")
    if not all(isinstance(value, str) and value for value in (extension, page, epoch)):
        return None, None
    identity = ExtensionRegistrationIdentity(cast(str, extension), cast(str, epoch))
    current = registry.current_page(identity, cast(str, page))
    if current is None:
        return None, None
    return identity, current[0]

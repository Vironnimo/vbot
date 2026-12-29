"""FastAPI HTTP routes and application factory."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import ExitStack, aclosing, asynccontextmanager, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

from core.access import AGENT_CLI_HEADER
from core.access.config import AccessConfig, access_config, inferred_access_mode
from core.extensions.oauth_redirects import CALLBACK_PATH as OAUTH_CALLBACK_PATH
from core.tools.shell_environment import NO_CLI_LAUNCHERS, CliLaunchers
from core.tools.terminal_manager import TerminalNotFoundError
from core.utils.config import Config
from core.utils.server_control import (
    CONTROL_INITIATOR_HEADER,
    CONTROL_SHUTDOWN_PATH,
    CONTROL_TOKEN_HEADER,
    is_authorized_control_token,
    normalize_stop_initiator,
)
from core.utils.surrogates import without_lone_surrogates
from core.utils.workers import BoundedWorkerPool, settle_before_cancelling
from server._app_lifecycle import (
    _app_chat_runs,
    _event_unsubscribers,
    _fire_extension_startup,
    _initialize_app_state,
    _shutdown_device_flow_engine,
    _shutdown_live_calls,
    _shutdown_local_catalog_refresh,
    _shutdown_log_viewer,
    _shutdown_model_list_refreshes,
    _shutdown_runtime,
    _shutdown_statistics_warmup,
    _start_speech_preload,
    _start_statistics_warmup,
)
from server._bind import ServerBindState, _resolve_server_bind, _runtime_config
from server._computer_socket import serve_computer_socket
from server._cron_webhooks import register_webhook_routes, webhook_base_url
from server._direct_inputs import register_input_routes
from server._file_routes import _file_actor, register_file_routes
from server._http_dependencies import (
    _FASTAPI_IMPORT_ERROR,
    FastAPI,
    FastAPIType,
    HTTPException,
    PydanticSerializationError,
    Request,
    Response,
    TypeAdapter,
    WebSocket,
    WebSocketDisconnect,
)
from server._media_transfers import register_transfer_routes
from server._oauth_callback import callback_url as oauth_callback_url
from server._oauth_callback import oauth_callback_response
from server._origins import _BrowserOriginGuardMiddleware, _configured_browser_origins
from server._request_bodies import _read_json_payload_with_limit, _require_json_media_type
from server._response_encoding import (
    EncodingPreference,
    build_encoded_response,
    encode_body,
    encoding_refused,
    negotiate_encoding,
)
from server._run_routes import register_run_routes
from server._speech_routes import register_speech_routes
from server._streams import (
    REPLAY_STATUS_RESUMED,
    ServerReplayGapError,
    _active_runs_snapshot,
    _bus_epoch,
    _bus_last_sequence,
    _close_log_stream,
    _connection_replay_status,
    _parse_after_sequence,
    _parse_query_string,
    _queues_snapshot,
    _register_ws_client,
    _server_identity,
    _session_activity_snapshot,
    _shared_socket_frames,
    _stream_websocket_events,
    _unregister_ws_client,
)
from server._terminal_socket import serve_terminal_socket
from server._upload_routes import register_upload_routes
from server._webui import WEBUI_DOCUMENT_CACHE_HEADERS as WEBUI_DOCUMENT_CACHE_HEADERS
from server._webui import mount_webui
from server._widget_routes import register_widget_routes
from server.access import (
    AccessGuard,
    AccessService,
    bound_principal,
    register_access_routes,
    scope_principal,
)
from server.access._rules import host_policy
from server.events import (
    RESOURCE_KIND_AGENT_SECRETS,
    RESOURCE_KIND_DEVICES,
    SERVER_STOPPING_EVENT,
)
from server.file_delivery import FileDelivery
from server.live.owner import LIVE_SOCKET_CLOSE_UNKNOWN_CALL
from server.portals import PortalServer
from server.rpc.errors import RPC_ERROR_INTERNAL, RPC_ERROR_INVALID_REQUEST
from server.rpc.event_bridge import publish_resource_changed
from server.rpc.managed_service_methods import close_services, start_services
from server.rpc.methods import dispatch_rpc

if TYPE_CHECKING:
    from server.access.tls import TlsContextHolder

JsonObject = dict[str, Any]

WEBUI_DIST_DIR = Path(__file__).resolve().parents[1] / "webui" / "dist"


class _VerificationOnlyGuardMiddleware:
    """Expose only startup health, static UI reads, and private shutdown."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: JsonObject, receive: Any, send: Any) -> None:
        scope_type = scope.get("type")
        if scope_type == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope_type == "http":
            path = str(scope.get("path") or "")
            method = str(scope.get("method") or "")
            allowed = (
                path == "/health"
                or path == CONTROL_SHUTDOWN_PATH
                or (method in {"GET", "HEAD"} and (path == "/" or path.startswith("/assets/")))
            )
            if not allowed:
                body = b'{"detail":"Server is verifying an application update"}'
                await send(
                    {
                        "type": "http.response.start",
                        "status": 503,
                        "headers": [
                            (b"content-type", b"application/json"),
                            (b"content-length", str(len(body)).encode("ascii")),
                        ],
                    }
                )
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)


def create_app(
    *,
    runtime: Any | None = None,
    config: Config | None = None,
    server_bind: ServerBindState | None = None,
    shutdown_token: str | None = None,
    request_shutdown: Callable[[str], None] | None = None,
    shutdown_event: asyncio.Event | None = None,
    listener_ready: asyncio.Event | None = None,
    request_restart: Callable[[], None] | None = None,
    cli_launchers: CliLaunchers = NO_CLI_LAUNCHERS,
    safe_startup_mode: Literal["verification", "test"] | None = None,
    on_ready: Callable[[Any], None] | None = None,
    on_stopped: Callable[[bool], None] | None = None,
    access: AccessConfig | None = None,
    local_access_token: str | None = None,
    tls: TlsContextHolder | None = None,
) -> FastAPIType:
    """Create the FastAPI app and wire runtime services into app state.

    ``access`` is the server's access configuration; without one the access
    mode follows the bind host (loopback: ``local``, otherwise ``lan``).
    ``local_access_token`` is this start's local access token, which the
    access guard accepts only from direct loopback peers. ``tls`` is the direct
    TLS certificate the server's listener serves, which Portal listeners serve too.

    ``request_shutdown`` receives who asked for the shutdown (a
    ``STOP_INITIATORS`` value or ``unknown``). ``on_ready`` receives the
    started Runtime once at the end of lifespan startup, before the server
    accepts connections; ``on_stopped`` runs once at the end of lifespan
    shutdown, after the Runtime stopped, and receives whether it stopped cleanly.
    A failed Runtime shutdown is reported only that way, not raised to uvicorn:
    the Runtime already logged each failed step.
    The process host sets ``shutdown_event`` when it starts stopping, ending SSE
    before it waits for HTTP responses and enters lifespan teardown.
    """
    if FastAPI is None:
        raise RuntimeError(
            "FastAPI is required to create the server app"
        ) from _FASTAPI_IMPORT_ERROR
    app_runtime = (
        runtime
        if runtime is not None
        else _build_default_runtime(
            config, cli_launchers=cli_launchers, safe_startup_mode=safe_startup_mode
        )
    )
    effective_safe_mode = getattr(app_runtime, "safe_startup_mode", safe_startup_mode)
    resolved_server_bind = _resolve_server_bind(
        config=config or _runtime_config(app_runtime),
        server_bind=server_bind,
    )
    access_settings = access or access_config(
        inferred_access_mode(resolved_server_bind["listen_host"])
    )
    access_service = AccessService(
        access_settings,
        local_token=local_access_token,
        bind_host=resolved_server_bind["listen_host"],
    )
    file_delivery = FileDelivery(attachments=lambda: app_runtime.attachment_store)

    @asynccontextmanager
    async def lifespan(app: FastAPIType) -> AsyncIterator[None]:
        await app_runtime.start_async(defer_background=True)
        from server._log_sources import build_log_viewer

        server_logger = logging.getLogger("vbot.server.app")
        runtime_bindings = ExitStack()
        state_initialized = False
        access_started = False
        log_viewer = None
        portal_server = None
        app.state.shutdown_event = shutdown_event if shutdown_event is not None else asyncio.Event()
        app.state.local_catalog_refresh_task = None
        app.state.statistics_warmup_task = None
        try:
            log_viewer = await build_log_viewer(app_runtime.storage.data_dir)
            _initialize_app_state(
                app,
                app_runtime,
                runtime_bindings=runtime_bindings,
                server_bind=resolved_server_bind,
                server_hosts=access_service.server_hosts,
                log_viewer=log_viewer,
                file_delivery=file_delivery,
            )
            state_initialized = True
            app.state.access = access_service
            access_started = True
            await access_service.start(
                app_runtime.storage.data_dir,
                on_change=lambda: publish_resource_changed(app.state, RESOURCE_KIND_DEVICES),
            )
            portal_server = PortalServer(
                registry=app_runtime.portals,
                access=access_service,
                file_delivery=file_delivery,
                listen_host=resolved_server_bind["listen_host"],
                own_port=resolved_server_bind["listen_port"],
                tls=tls,
            )
            app_runtime.portals.attach(portal_server)
            _publish_secret_changes(app, app_runtime)
            oauth_redirects = getattr(app_runtime, "oauth_redirects", None)
            if oauth_redirects is not None:
                oauth_redirects.bind(_oauth_callback_url(access_settings, resolved_server_bind))
            _bind_webhook_url(app_runtime, access_settings, resolved_server_bind)
            app.state.control_token = shutdown_token
            app.state.server_identity = _server_identity(app_runtime)
            app.state.request_restart = request_restart
            app.state.activity.start()
            app.state.statistics_warmup_task = (
                None if effective_safe_mode is not None else _start_statistics_warmup(app.state)
            )
            if effective_safe_mode is None:
                await app_runtime.chat_loop.restore_accessor_inputs()
                await _fire_extension_startup(app_runtime)
                app_runtime.command_dispatcher.start(
                    lambda change: publish_resource_changed(
                        app.state, change.kind, scope=dict(change.scope)
                    )
                )
                _start_speech_preload(app_runtime)
                # A missing or incompatible runtime Model DB is detected before the
                # sweep below can publish a new one.
                app_runtime.start_installation_catalog_restore()
                app_runtime.start_external_catalog_refresh()
            # Local model catalogs (auto_refresh connections, e.g. Ollama) refresh
            # in the background — never blocking startup; the method itself is
            # throttled and swallows failures.
            app.state.local_catalog_refresh_task = (
                None
                if effective_safe_mode is not None
                else app_runtime.start_auto_catalog_refresh()
            )
            server_logger.debug(
                "Server application ready on %s:%s",
                resolved_server_bind["listen_host"],
                resolved_server_bind["listen_port"],
            )
            app_runtime.activate_bootstrap()
            if effective_safe_mode is None:
                await start_services(app.state)
            if on_ready is not None:
                on_ready(app_runtime)
            app_runtime.start_background()
            if effective_safe_mode is None:
                app.state.update_availability.start()
            yield
        finally:
            app.state.shutdown_event.set()

            async def close() -> None:
                services_stopped_cleanly = True
                closing = asyncio.current_task()
                interrupted: asyncio.CancelledError | None = None

                @contextmanager
                def cleanup_step() -> Iterator[None]:
                    nonlocal services_stopped_cleanly, interrupted
                    try:
                        yield
                    except (Exception, asyncio.CancelledError) as error:
                        services_stopped_cleanly = False
                        # A cancelled child is a failed step. Defer cancellation of
                        # cleanup itself until every owner and on_stopped have run.
                        if (
                            isinstance(error, asyncio.CancelledError)
                            and closing is not None
                            and closing.cancelling()
                        ):
                            interrupted = error
                        else:
                            server_logger.exception("Server application cleanup failed")

                try:
                    server_logger.debug("Server application stopping")
                    if state_initialized:
                        with cleanup_step():
                            await app.state.media_transfers.aclose()
                        with cleanup_step():
                            await close_services(app.state)
                        with cleanup_step():
                            await _shutdown_live_calls(app.state, server_logger)
                        with cleanup_step():
                            await _shutdown_local_catalog_refresh(
                                app.state.local_catalog_refresh_task,
                                server_logger,
                            )
                        with cleanup_step():
                            await _shutdown_statistics_warmup(app.state.statistics_warmup_task)
                        with cleanup_step():
                            await app.state.activity.aclose()
                        with cleanup_step():
                            await app.state.update_availability.aclose()
                    for unsubscribe in _event_unsubscribers(app.state):
                        with cleanup_step():
                            unsubscribe()
                    if log_viewer is not None:
                        with cleanup_step():
                            await _shutdown_log_viewer(log_viewer, server_logger)
                    if state_initialized:
                        with cleanup_step():
                            await _shutdown_device_flow_engine(
                                getattr(app.state, "device_flow_engine", None),
                                server_logger,
                            )
                        with cleanup_step():
                            await _shutdown_model_list_refreshes(app_runtime)
                    if portal_server is not None:
                        with cleanup_step():
                            app_runtime.portals.detach()
                        with cleanup_step():
                            await portal_server.aclose()
                    if access_started:
                        with cleanup_step():
                            await access_service.close()
                finally:
                    runtime_stopped_cleanly = False
                    with cleanup_step():
                        runtime_stopped_cleanly = await _shutdown_runtime(app_runtime)
                    # Extensions can still publish while their Runtime is closing.
                    with cleanup_step():
                        runtime_bindings.close()
                    if on_stopped is not None:
                        with cleanup_step():
                            on_stopped(runtime_stopped_cleanly and services_stopped_cleanly)
                if interrupted is not None:
                    raise interrupted

            await settle_before_cancelling(close())

    # No generated API docs: the access guard serves every GET outside the server
    # namespaces as the public WebUI shell.
    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    if effective_safe_mode == "verification":
        app.add_middleware(_VerificationOnlyGuardMiddleware)
    app.add_middleware(
        _BrowserOriginGuardMiddleware,
        allowed_origins=_configured_browser_origins(resolved_server_bind)
        | _public_browser_origins(access_settings),
        same_origin_port=resolved_server_bind["listen_port"],
        same_origin_hosts=host_policy(
            access_settings, bind_host=resolved_server_bind["listen_host"]
        ).names,
        allow_same_origin_ip=resolved_server_bind["listen_host"] in {"0.0.0.0", "::"},
    )
    # Added last, so it runs first: before the Origin guard and routing.
    app.add_middleware(
        AccessGuard,
        service=access_service,
        file_delivery=file_delivery,
        listener_ready=listener_ready,
    )
    register_access_routes(app, access_service)
    register_webhook_routes(app, access_service)
    register_input_routes(app, access_service)

    @app.get("/health")
    async def health() -> JsonObject:
        return {"status": "ok"}

    @app.get(OAUTH_CALLBACK_PATH, include_in_schema=False)
    async def oauth_callback(request: Request) -> Response:
        redirects = getattr(request.app.state.runtime, "oauth_redirects", None)
        return oauth_callback_response(redirects, request.query_params.multi_items())

    @app.post(CONTROL_SHUTDOWN_PATH, status_code=202, include_in_schema=False)
    async def shutdown(request: Request) -> JsonObject:
        provided_token = request.headers.get(CONTROL_TOKEN_HEADER)
        if not is_authorized_control_token(provided_token, shutdown_token):
            raise HTTPException(status_code=404)
        if request_shutdown is None:
            raise HTTPException(status_code=503, detail="Server shutdown is unavailable")
        initiator = normalize_stop_initiator(request.headers.get(CONTROL_INITIATOR_HEADER))
        # Tell open app clients who stops the server before uvicorn closes their sockets.
        request.app.state.event_bus.publish(SERVER_STOPPING_EVENT, {"initiator": initiator})
        request_shutdown(initiator)
        return {"status": "stopping"}

    @app.post("/api/rpc")
    async def rpc(request: Request) -> Response:
        _require_json_media_type(request)
        encoding = negotiate_encoding(request)
        if encoding is None:
            return encoding_refused()
        try:
            payload = await _read_json_payload_with_limit(request)
        except ValueError:
            return await _rpc_response(
                request,
                {
                    "ok": False,
                    "error": {
                        "code": RPC_ERROR_INVALID_REQUEST,
                        "message": "RPC request body must be valid JSON",
                    },
                },
                encoding=encoding,
            )
        try:
            # Only handlers of this request act for its principal, never tasks it starts.
            with bound_principal(
                scope_principal(request.scope), agent_cli=AGENT_CLI_HEADER in request.headers
            ):
                result = await dispatch_rpc(request.app.state, payload)
                return await _rpc_response(
                    request, result, delivery=file_delivery, encoding=encoding
                )
        except Exception:
            # The dispatcher logged the original failure; never expose its details.
            return await _rpc_response(
                request,
                {
                    "ok": False,
                    "error": {"code": RPC_ERROR_INTERNAL, "message": "Internal server error"},
                },
                status_code=500,
                encoding=encoding,
            )

    register_transfer_routes(app)
    register_upload_routes(app)
    register_speech_routes(app)
    register_widget_routes(app)

    register_file_routes(app)
    register_run_routes(app)

    @app.websocket("/ws")
    async def websocket_events(websocket: WebSocket) -> None:
        await websocket.accept()
        event_bus = websocket.app.state.event_bus
        client_epoch = _parse_query_string(websocket.query_params.get("epoch"))
        client_after_sequence = _parse_after_sequence(websocket.query_params.get("after_sequence"))
        # Register this window in the presence roster *before* reading the hello
        # high-water mark and *before* the subscribe loop. Publishing the connect
        # signal first means its sequence sits at or below the live-only floor,
        # so this window does not replay its own presence event while other
        # windows still see it.
        client_entry = _register_ws_client(websocket)
        try:
            # Events published during the hello send replay from this floor. If
            # retention loses the replay head, close without advancing the cursor.
            last_sequence_at_hello = _bus_last_sequence(event_bus)
            replay_status = _connection_replay_status(
                event_bus,
                client_epoch=client_epoch,
                client_after_sequence=client_after_sequence,
                last_sequence=last_sequence_at_hello,
            )
            state = websocket.app.state
            active_runs = _active_runs_snapshot(state)
            hello_frame: JsonObject = {
                "type": "connection_ready",
                "epoch": _bus_epoch(event_bus),
                "last_sequence": last_sequence_at_hello,
                "replay_status": replay_status,
                "active_runs": active_runs,
                "permissions_approvals": _app_chat_runs(state).approvals_snapshot(),
                "provider_usage": state.runtime.provider_usage.observations(),
                "app": {
                    "activities": state.activity.activities,
                    "application_update": state.update_availability.status_without_io(),
                    "webui_build_id": state.webui_build_id,
                },
                "queues": _queues_snapshot(state),
                "session_activity": _session_activity_snapshot(state),
                "server": state.server_identity,
            }
            if replay_status == REPLAY_STATUS_RESUMED:
                subscribe_after_sequence = client_after_sequence
            else:
                subscribe_after_sequence = last_sequence_at_hello
            async with aclosing(
                _shared_socket_frames(
                    event_bus, hello_frame, after_sequence=subscribe_after_sequence
                )
            ) as frames:
                # The stream owns the connection snapshot until the first send.
                del hello_frame, active_runs
                await _stream_websocket_events(
                    websocket,
                    frames,
                    file_delivery=file_delivery,
                    file_actor=_file_actor(websocket.scope),
                    shared_bus=event_bus,
                )
        except ServerReplayGapError:
            await websocket.close(code=1013, reason="Replay gap; reconnect")
        except WebSocketDisconnect:
            return
        finally:
            _unregister_ws_client(websocket.app.state, client_entry)

    @app.websocket("/ws/logs")
    async def websocket_logs(websocket: WebSocket) -> None:
        await websocket.accept()
        file_name = websocket.query_params.get("file")
        cursor = websocket.query_params.get("cursor")
        stream = websocket.app.state.log_viewer.subscribe(file_name or "", cursor=cursor)
        try:
            if await _stream_websocket_events(websocket, stream):
                # The file's watcher stopped; the accessor reads again and reconnects.
                await websocket.close(code=1011, reason="log stream ended")
        except ValueError:
            # A WebSocket close reason has only 123 UTF-8 bytes. Neither a
            # submitted name nor a full filesystem path belongs in this frame.
            await websocket.close(code=1008, reason="invalid log file name or cursor")
        except FileNotFoundError:
            await websocket.close(code=1008, reason="log file not found")
        except OSError as exc:
            # A share lock or a virus scanner can deny a read for a moment; the
            # accessor's reconnect reads again and resubscribes.
            logging.getLogger("vbot.server.app").warning(
                "Live-log stream closed after a failed file read (file=%s error=%s: %s)",
                file_name,
                type(exc).__name__,
                exc,
            )
            await websocket.close(code=1011, reason="log file could not be read")
        except WebSocketDisconnect:
            return
        finally:
            await _close_log_stream(stream)

    @app.websocket("/ws/computers")
    async def websocket_computer(websocket: WebSocket) -> None:
        try:
            await serve_computer_socket(websocket, websocket.app.state.runtime.computers)
        except WebSocketDisconnect:
            return

    @app.websocket("/ws/terminals/{terminal_id}")
    async def websocket_terminal(websocket: WebSocket, terminal_id: str) -> None:
        await websocket.accept()
        manager = websocket.app.state.runtime.terminal_manager
        try:
            await serve_terminal_socket(websocket, manager, terminal_id)
        except TerminalNotFoundError:
            # The submitted id can exceed the close frame's 123-byte reason limit.
            await websocket.close(code=1008, reason="Terminal Session not found")
        except WebSocketDisconnect:
            return

    @app.websocket("/ws/live/{call_id}")
    async def websocket_live(websocket: WebSocket, call_id: str) -> None:
        await websocket.accept()
        owner = websocket.app.state.live_calls.attach(call_id)
        if owner is None:
            await websocket.close(code=LIVE_SOCKET_CLOSE_UNKNOWN_CALL, reason="Unknown Live call")
            return
        try:
            async with aclosing(owner.frames()) as frames:
                await _stream_websocket_events(
                    websocket,
                    frames,
                    on_binary=owner.receive_audio,
                    on_text=owner.receive_text,
                    file_delivery=file_delivery,
                    file_actor=_file_actor(websocket.scope),
                )
            if owner.finished and owner.close_code is not None:
                await websocket.close(code=owner.close_code)
        except WebSocketDisconnect:
            return
        finally:
            owner.detach()

    mount_webui(app, WEBUI_DIST_DIR)

    return app


_RPC_ANSWER: Any = TypeAdapter(JsonObject) if TypeAdapter is not None else None
_RPC_RESPONSE_WORKERS = BoundedWorkerPool(name="rpc-response", max_workers=4)


def _rpc_json(answer: JsonObject) -> bytes:
    """Encode one RPC answer the way FastAPI encodes a returned object.

    Text a Model, a file name or a Provider produced can hold lone surrogates,
    which UTF-8 cannot encode. Such an answer is encoded again with each one
    replaced by U+FFFD instead of failing the request; every other answer takes
    FastAPI's own single encoding pass.
    """
    try:
        return cast(bytes, _RPC_ANSWER.dump_json(answer))
    except PydanticSerializationError:
        return cast(bytes, _RPC_ANSWER.dump_json(without_lone_surrogates(answer)))


async def _rpc_response(
    request: Request,
    answer: JsonObject,
    *,
    encoding: EncodingPreference,
    status_code: int = 200,
    delivery: FileDelivery | None = None,
) -> Response:
    return await _RPC_RESPONSE_WORKERS.run(
        _render_rpc_response, answer, encoding, status_code, delivery, _file_actor(request.scope)
    )


def _render_rpc_response(
    answer: JsonObject,
    encoding: EncodingPreference,
    status_code: int,
    delivery: FileDelivery | None,
    file_actor: str | None,
) -> Response:
    if delivery is not None:
        answer = delivery.bind_payload(answer, file_actor)
    body, coding = encode_body(_rpc_json(answer), encoding)
    return build_encoded_response(
        body, coding, media_type="application/json", status_code=status_code
    )


def _build_default_runtime(
    config: Config | None,
    *,
    cli_launchers: CliLaunchers = NO_CLI_LAUNCHERS,
    safe_startup_mode: Literal["verification", "test"] | None = None,
) -> Any:
    from core.runtime import Runtime

    return Runtime(
        config or Config(), cli_launchers=cli_launchers, safe_startup_mode=safe_startup_mode
    )


def _public_browser_origins(access: AccessConfig) -> frozenset[tuple[str, str, int]]:
    """The configured public origin of ``authenticated`` mode, if any."""
    origin = access.public_origin()
    return frozenset() if origin is None else frozenset({origin})


def _bind_webhook_url(runtime: Any, access: AccessConfig, server_bind: ServerBindState) -> None:
    """Tell Cron the address its webhook URLs start with; a Runtime without Cron has none."""
    try:
        cron_service = runtime.cron_service
    except AttributeError, RuntimeError:
        return
    cron_service.bind_webhook_url(*webhook_base_url(access, server_bind))


def _publish_secret_changes(app: Any, app_runtime: Any) -> None:
    """Clients reload Agent Secrets when a Secret or a pending Secret request changes."""
    try:
        secrets = app_runtime.agent_secrets
        requests = app_runtime.secret_requests
    except AttributeError, RuntimeError:  # a Runtime without Agent Secrets
        return
    secrets.add_change_listener(
        lambda _change: publish_resource_changed(app.state, RESOURCE_KIND_AGENT_SECRETS)
    )
    requests.set_change_listener(
        lambda _request_id: publish_resource_changed(app.state, RESOURCE_KIND_AGENT_SECRETS)
    )


def _oauth_callback_url(access: AccessConfig, server_bind: ServerBindState) -> str | None:
    """Behind a public URL the browser comes back there; otherwise to loopback."""
    if access.public_url is not None:
        return f"{access.public_url}{OAUTH_CALLBACK_PATH}"
    return oauth_callback_url(server_bind)

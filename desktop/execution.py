"""Computer capabilities supplied by the running Desktop to its selected server.

The native connection belongs to the window's lifetime, independently of the
WebUI document. A server scope owns its capability handlers across network
reconnects; changing server or ending the Desktop closes those handlers.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any, Protocol

from core.utils.workers import settle_before_cancelling
from desktop._execution_grants import (
    SharingError,
    apply_grants,
    automatic_routing,
    computer_name,
    enabled_grants,
    normalize_changes,
)
from desktop._execution_scope import ExecutionScope
from desktop._execution_socket import (
    ERROR_CODE,
    NativeLink,
    connect_socket,
    handshake,
)
from desktop._execution_socket import (
    MAX_PENDING_CALLS as MAX_PENDING_CALLS,
)
from desktop._execution_socket import (
    Socket as Socket,
)
from desktop._http import retry_after_seconds
from desktop.credentials import DeviceTokenStore
from desktop.extensions import (
    BeforeReload,
    DesktopExtensionCatalog,
    HandlerFactory,
    NativeCapability,
)
from desktop.extensions import (
    ExecutionHandler as ExecutionHandler,
)
from desktop.server_address import parse_server_address
from desktop.settings import COMPUTER_SHARING_KEY, read_section, update_section

if TYPE_CHECKING:
    from desktop.wakeword.controller import VoiceController

logger = logging.getLogger("vbot.desktop.execution")
MAX_REMEMBERED_CALLS = 4096
RETIREMENT_TIMEOUT = 10.0


class Authorization(Protocol):
    def header(self, server_url: str) -> str | None: ...

    def rejected(self, server_url: str, header: str | None) -> bool: ...


class ComputerSharing:
    """Thread-safe Desktop settings/lifecycle facade around one native async loop."""

    def __init__(
        self,
        *,
        settings_path: Path,
        identities: DeviceTokenStore,
        authorization: Authorization,
        factories: Mapping[str, HandlerFactory],
        voice: VoiceController | None = None,
        capabilities: Mapping[str, NativeCapability] | None = None,
        extension_records: list[dict[str, Any]] | None = None,
        extension_catalog: DesktopExtensionCatalog | None = None,
        publish: Callable[[Mapping[str, Any]], None] = lambda _status: None,
        connector: Callable[..., Any] = connect_socket,
        available: Mapping[str, bool] | None = None,
        reload_extensions: Callable[
            [DesktopExtensionCatalog, BeforeReload], DesktopExtensionCatalog
        ]
        | None = None,
    ) -> None:
        self._settings_path = settings_path
        self._settings = read_section(COMPUTER_SHARING_KEY, settings_path)
        self._identities = identities
        self._authorization = authorization
        self._voice = voice
        if extension_catalog is not None:
            if capabilities is not None or extension_records is not None:
                raise ValueError("An Extension catalog is the complete native declaration snapshot")
            capabilities = extension_catalog.capabilities
            extension_records = extension_catalog.records
        self._capabilities = (
            dict(capabilities)
            if capabilities is not None
            else {
                name: NativeCapability(name, "builtin", name, "", factory)
                for name, factory in factories.items()
            }
        )
        if set(self._capabilities) != set(factories):
            raise ValueError("Native capability declarations must match their factories")
        self._extension_records = list(extension_records or ())
        self._extension_catalog = extension_catalog or DesktopExtensionCatalog(
            dict(self._capabilities), list(self._extension_records)
        )
        self._reload_extensions = reload_extensions
        self._catalog_revision = 0
        self._reloading = False
        self._publish = publish
        self._connector = connector
        self._available = {
            name: declaration.available for name, declaration in self._capabilities.items()
        }
        if available is not None:
            self._available.update(available)
        self._lock = threading.RLock()
        self._update_lock = threading.Lock()
        self._origin = ""
        self._server_url = ""
        self._selection = 0
        self._refused_selection: int | None = None
        self._retry_at: dict[str, float] = {}
        self._closed = False
        self._quiescing = False
        self._switching_server = False
        self._disabling_terminal = False
        self._starting_terminals = 0
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._changed: asyncio.Event | None = None
        self._scope: ExecutionScope | None = None
        self._link: NativeLink | None = None
        self._connected = False
        self._serving_header: str | None = None
        self._welcomes = 0
        self._error_code: str | None = None
        self._last_status: dict[str, Any] | None = None
        self._capability_errors: dict[str, str] = {}

    def start(self) -> None:
        with self._lock:
            if self._closed or self._thread is not None:
                return
            thread = threading.Thread(
                target=self._thread_main, name="vbot-desktop-computer", daemon=True
            )
            try:
                thread.start()
            except RuntimeError:
                logger.exception("Desktop computer execution could not start")
            else:
                self._thread = thread
                return
        self._set_connection(False, "computer_execution_failed")

    def set_server_url(self, server_url: str) -> None:
        address = parse_server_address(server_url.rstrip("/"), None) if server_url else None
        with self._lock:
            origin = address.origin if address else ""
            if origin == self._origin:
                # A completed pairing can replace this origin's credential; every
                # other reconnect of the window keeps the healthy native link.
                if (
                    not self._connected
                    or self._authorization.header(self._server_url) != self._serving_header
                ):
                    self._selection += 1
                    self._wake()
                return
            self._selection += 1
            if self._scope is not None:
                # Switching back before the worker wakes still ends this lifetime.
                self._scope.closing = True
            self._origin = origin
            self._server_url = address.url if address else ""
            self._connected = False
            self._error_code = None
            self._capability_errors.clear()
            self._wake()
        self._report()

    def status(self) -> dict[str, Any]:
        with self._lock:
            settings = self._settings
            choices = self._sharing_choices()
            identity = self._identities.computer_identity(self._origin) if self._origin else None
            return {
                "computer_id": identity.computer_id if identity else None,
                "name": computer_name(settings.get("name")),
                "server_url": self._server_url,
                "connected": self._connected,
                "capabilities": enabled_grants(settings, self._origin, choices),
                "capability_catalog": [item.describe() for item in choices.values()],
                "extensions": [dict(record) for record in self._extension_records]
                + [
                    {"name": name, "status": "failed", "error": reason, "capability_errors": []}
                    for name, reason in self._capability_errors.items()
                    if name not in choices
                ],
                "reload_supported": self._reload_extensions is not None
                and (
                    self._link is None or self._scope is not None and self._scope.capability_updates
                ),
                "reloading": self._reloading,
                "catalog_revision": self._catalog_revision,
                "capability_errors": dict(self._capability_errors),
                "available": {
                    name: allowed and name not in self._capability_errors
                    for name, allowed in self._available.items()
                    if name in choices
                },
                "active_terminals": self.active_terminals,
                "error_code": self._error_code,
            }

    def _sharing_choices(self) -> dict[str, NativeCapability]:
        return {
            name: item for name, item in self._capabilities.items() if not automatic_routing(item)
        }

    @property
    def active_terminals(self) -> int:
        with self._lock:
            handler = self._scope.handlers.get("terminal") if self._scope else None
            if handler is None and self._scope is not None and "terminal" in self._scope.retiring:
                handler = self._scope.retiring["terminal"][0]
            count = getattr(handler, "active_count", 0)
            return max(
                count if isinstance(count, int) and count >= 0 else 0, self._starting_terminals
            )

    def allow_close(self, confirm: Callable[[str, str], bool]) -> bool:
        """Fence new work before checking whether quitting needs the user's choice."""
        with self._lock:
            self._quiescing = True
            count = self.active_terminals
        if not count:
            return True
        try:
            allowed = confirm(
                "Close vBot Desktop?",
                f"{count} local terminal(s) are still running. Closing vBot Desktop stops "
                "their programs and disconnects this computer. Close it?",
            )
        except Exception:
            logger.warning("The Desktop could not confirm stopping local terminals", exc_info=True)
            allowed = False
        if not allowed:
            self.resume()
        return bool(allowed)

    def prepare_restart(self) -> bool:
        """Fence new work for an update only while no local terminal needs preserving."""
        with self._lock:
            if self.active_terminals or self._switching_server or self._disabling_terminal:
                return False
            self._quiescing = True
            return True

    @contextmanager
    def changing_server(
        self, server_url: str, confirm: Callable[[str, str], bool]
    ) -> Iterator[bool]:
        """Fence admission while a ready target replaces the selected server."""
        target = parse_server_address(server_url.rstrip("/"), None)
        with self._lock:
            origin = self._origin
            changing = bool(origin and origin != target.origin)
            busy = (
                self._closed
                or self._quiescing
                or self._switching_server
                or self._disabling_terminal
            )
            if changing and not busy:
                self._switching_server = True
            count = self.active_terminals
        if busy or not changing:
            yield not busy
            return
        try:
            allowed = True
            if count:
                try:
                    allowed = confirm(
                        "Switch vBot server?",
                        f"{count} local terminal(s) are still running. Switching to "
                        f"{target.origin} stops their programs and disconnects this computer "
                        "from its current server. Switch server?",
                    )
                except Exception:
                    logger.warning("The Desktop could not confirm switching servers", exc_info=True)
                    allowed = False
            with self._lock:
                allowed = bool(
                    allowed and self._origin == origin and not self._closed and not self._quiescing
                )
            yield allowed
        finally:
            with self._lock:
                self._switching_server = False

    def resume(self) -> None:
        """Release a closing/restart fence when the window remains open."""
        with self._lock:
            self._quiescing = False

    @contextmanager
    def removing_server(
        self, origin: str, confirm: Callable[[str, str], bool] | None
    ) -> Iterator[None]:
        """Serialize removal with grant edits, including any pending native consent."""
        with self._update_lock:
            with self._lock:
                active = self._origin == origin
                self._disabling_terminal = active
            try:
                if active:
                    self._confirm_stop_terminals(confirm)
                with self._lock:
                    try:
                        yield
                    finally:
                        # The settings write can succeed even if removing the
                        # separate sign-in fails. Refresh before admitting calls.
                        self._apply_settings_locked(
                            read_section(COMPUTER_SHARING_KEY, self._settings_path)
                        )
                        if self._origin == origin:
                            self._wake()
            finally:
                with self._lock:
                    self._disabling_terminal = False

    def _apply_settings_locked(self, settings: dict[str, Any]) -> None:
        """Fence revoked handlers even if the next edit immediately restores the grant."""
        self._settings = settings
        scope = self._scope
        if scope is not None and scope.origin == self._origin:
            grants = enabled_grants(settings, scope.origin, self._capabilities)
            scope.revoked.update(name for name, enabled in grants.items() if not enabled)

    def _confirm_stop_terminals(self, confirm: Callable[[str, str], bool] | None) -> None:
        count = self.active_terminals
        if not count:
            return
        try:
            allowed = confirm is not None and confirm(
                "Stop sharing Terminal?",
                f"{count} local terminal(s) are still running. Turning off Terminal "
                "sharing stops their programs. Turn it off?",
            )
        except Exception:
            logger.warning("The Desktop could not confirm stopping local terminals", exc_info=True)
            allowed = False
        if not allowed:
            raise SharingError("declined", "Terminal sharing stays on")

    def update(
        self,
        changes: Any,
        *,
        expected_server: str,
        authorize: Callable[[str, list[str], str | None], None] | None = None,
        confirm: Callable[[str, str], bool] | None = None,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        """Apply the native-approved settings only to the unchanged selected server.

        Turning Terminal off stops its running programs, so like quitting it
        asks first through ``confirm``; without one it refuses (``declined``).
        """
        # A confirmation may run on a different bridge thread. Serialize settings
        # mutations so another update cannot change the grant during the dialog.
        with self._update_lock:
            if expected_revision is not None and expected_revision != self._catalog_revision:
                raise SharingError(
                    "computer_catalog_changed",
                    "The local Extensions changed; review their sharing choices again",
                )
            return self._update(
                changes, expected_server=expected_server, authorize=authorize, confirm=confirm
            )

    def _update(
        self,
        changes: Any,
        *,
        expected_server: str,
        authorize: Callable[[str, list[str], str | None], None] | None,
        confirm: Callable[[str, str], bool] | None,
    ) -> dict[str, Any]:
        choices = self._sharing_choices()
        normalized = normalize_changes(changes, choices, self._available)
        with self._lock:
            if not self._origin or expected_server != self._server_url or self._closed:
                raise SharingError(
                    "computer_server_changed",
                    "The selected server changed; open the settings again",
                )
            origin = self._origin
            grants = enabled_grants(self._settings, origin, choices)
            enabling = [
                item
                for name, item in choices.items()
                if normalized.get(name) is True and not grants[name]
            ]
            renamed_to = normalized.get("name")
            if renamed_to == computer_name(self._settings.get("name")):
                renamed_to = None
            stopping = normalized.get("terminal") is False and grants.get("terminal", False)
            if stopping:
                self._disabling_terminal = True
        try:
            if stopping:
                self._confirm_stop_terminals(confirm)
            if authorize is not None:
                summaries = [
                    f"{item.label}: {item.description}" if item.description else item.label
                    for item in enabling
                ]
                authorize(expected_server, summaries, renamed_to)
            with self._lock:
                if not self._origin or expected_server != self._server_url or self._closed:
                    raise SharingError(
                        "computer_server_changed",
                        "The selected server changed; open the settings again",
                    )
                origin = self._origin

                apply = partial(
                    apply_grants,
                    normalized=normalized,
                    origin=origin,
                    capabilities=self._capabilities,
                    identities=self._identities,
                )
                self._apply_settings_locked(
                    update_section(COMPUTER_SHARING_KEY, apply, self._settings_path)
                )
                for capability in self._capabilities:
                    if normalized.get(capability) is False:
                        self._capability_errors.pop(capability, None)
                self._wake()
        finally:
            if stopping:
                with self._lock:
                    self._disabling_terminal = False
        logger.info("Computer sharing settings changed (fields=%s)", ",".join(sorted(normalized)))
        self._report()
        return self.status()

    def _require_reload_target_locked(self, expected_server: str) -> None:
        """Recheck after consent and again after imports, before publishing the catalog."""
        if (
            expected_server != self._server_url
            or self._closed
            or self._quiescing
            or self._switching_server
        ):
            raise SharingError(
                "computer_server_changed",
                "The selected server changed; open the settings again",
            )
        if self._link is not None and (self._scope is None or not self._scope.capability_updates):
            raise SharingError(
                "computer_reload_unavailable",
                "This server does not support live native Extension reload",
            )

    def reload_extensions(
        self, *, expected_server: str, confirm: Callable[[str, str], bool] | None = None
    ) -> dict[str, Any]:
        """Rescan only local packages after the bridge's native page consent.

        The existing owner fences changed handlers immediately, then retires
        their resources on its native loop. Unchanged handlers keep their scope.
        """
        with self._update_lock:
            with self._lock:
                if self._reload_extensions is None:
                    raise SharingError(
                        "computer_reload_unavailable", "Local Extension reload is unavailable"
                    )
                if self._link is not None and (
                    self._scope is None or not self._scope.capability_updates
                ):
                    raise SharingError(
                        "computer_reload_unavailable",
                        "This server does not support live native Extension reload",
                    )
                if expected_server != self._server_url or self._closed:
                    raise SharingError(
                        "computer_server_changed",
                        "The selected server changed; open the settings again",
                    )
                if self._reloading or self._quiescing or self._switching_server:
                    raise SharingError(
                        "computer_reload_busy",
                        "The Desktop is already changing its native capabilities",
                    )

            def before_load(affected: frozenset[str]) -> None:
                with self._lock:
                    if expected_server != self._server_url or self._closed:
                        raise SharingError(
                            "computer_server_changed",
                            "The selected server changed; open the settings again",
                        )
                    if self._link is not None and (
                        self._scope is None or not self._scope.capability_updates
                    ):
                        raise SharingError(
                            "computer_reload_unavailable",
                            "This server does not support live native Extension reload",
                        )
                    self._disabling_terminal = "terminal" in affected
                count = self.active_terminals if "terminal" in affected else 0
                if count:
                    try:
                        allowed = confirm is not None and confirm(
                            "Reload Desktop Extensions?",
                            f"{count} local terminal(s) are still running. The Terminal Extension "
                            "changed. Reloading stops their programs. Reload it?",
                        )
                    except Exception:
                        logger.warning(
                            "The Desktop could not confirm reloading local terminals", exc_info=True
                        )
                        allowed = False
                    if not allowed:
                        raise SharingError("declined", "The local Extensions were not reloaded")
                with self._lock:
                    self._require_reload_target_locked(expected_server)

            try:
                catalog = self._reload_extensions(self._extension_catalog, before_load)
                with self._lock:
                    self._require_reload_target_locked(expected_server)
                    previous_grants = enabled_grants(
                        self._settings, self._origin, self._capabilities
                    )
                    next_grants = enabled_grants(self._settings, self._origin, catalog.capabilities)
                    previous_active = {
                        name: item.identity
                        for name, item in self._capabilities.items()
                        if previous_grants[name] and item.available
                    }
                    next_active = {
                        name: item.identity
                        for name, item in catalog.capabilities.items()
                        if next_grants[name] and item.available
                    }
                    needs_reconfigure = previous_active != next_active or bool(
                        self._capability_errors
                    )
                    self._capabilities = dict(catalog.capabilities)
                    # The fingerprint baseline advances atomically with the
                    # accepted declarations, never merely because imports ran.
                    self._extension_catalog = catalog
                    self._available = {
                        name: item.available for name, item in self._capabilities.items()
                    }
                    self._extension_records = list(catalog.records)
                    self._capability_errors = {}
                    self._catalog_revision += 1
                    self._reloading = self._loop is not None and needs_reconfigure
                    if needs_reconfigure:
                        self._wake()
            finally:
                with self._lock:
                    self._disabling_terminal = False
        self._report()
        return self.status()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._wake()
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=30)
            if thread.is_alive():
                logger.error("Desktop computer execution did not close within 30 seconds")

    def _wake(self) -> None:
        if self._loop is not None and self._changed is not None:
            with contextlib.suppress(RuntimeError):
                self._loop.call_soon_threadsafe(self._changed.set)

    def _thread_main(self) -> None:
        try:
            asyncio.run(self.run())
        except Exception:
            logger.exception("Desktop computer execution stopped unexpectedly")
            self._set_connection(False, "computer_execution_failed")

    async def run(self) -> None:
        """Serve until close; also usable on an owned Event Loop in protocol tests."""
        with self._lock:
            self._loop = asyncio.get_running_loop()
            self._changed = asyncio.Event()
        retry_seconds = 1.0
        try:
            while not self._closed:
                self._changed.clear()
                with self._lock:
                    origin, server_url = self._origin, self._server_url
                    selection = self._selection
                    settings = self._settings
                    grants = enabled_grants(settings, origin, self._capabilities)
                    enabled = {
                        name
                        for name, allowed in grants.items()
                        if allowed and self._available[name]
                    }
                welcomes = self._welcomes
                try:
                    if self._scope is not None and (
                        self._scope.closing or self._scope.origin != origin or not enabled
                    ):
                        await self._close_scope()
                    if not origin or not enabled:
                        with self._lock:
                            self._reloading = False
                        self._set_connection(False, None)
                        self._report()
                        await self._changed.wait()
                        continue
                    identity = self._identities.computer_identity(origin, create=True)
                    assert identity is not None
                    if self._scope is not None and self._scope.identity != identity:
                        await self._close_scope()
                    with self._lock:
                        if self._scope is None:
                            self._scope = ExecutionScope(origin, identity)
                        scope = self._scope
                    await self._configure(scope)
                    # A settings change must still retire revoked handlers while
                    # the server refuses access. It cannot authorize a reconnect.
                    if self._refused_selection == self._selection:
                        await self._changed.wait()
                        continue
                    if origin in self._retry_at:
                        delay = self._retry_at[origin] - monotonic()
                        if delay > 0:
                            with contextlib.suppress(TimeoutError):
                                await asyncio.wait_for(self._changed.wait(), timeout=delay)
                            continue
                        del self._retry_at[origin]
                    await self._run_connection(
                        scope, server_url, computer_name(settings.get("name"))
                    )
                    retry_seconds = 1.0
                except _ServerRestartedError:
                    scope.closing = True
                    continue
                except Exception as error:
                    self._set_connection(False, _connection_error(error), selection=selection)
                    if self._welcomes != welcomes:
                        retry_seconds = 1.0  # a working link lost later starts a fresh backoff
                if self._closed or self._changed.is_set():
                    continue
                try:
                    await asyncio.wait_for(self._changed.wait(), timeout=retry_seconds)
                except TimeoutError:
                    retry_seconds = min(30.0, retry_seconds * 2)
        finally:
            try:
                await self._close_scope()
            finally:
                self._set_connection(False, None)
                with self._lock:
                    self._loop = None
                    self._changed = None

    async def _run_connection(self, scope: ExecutionScope, server_url: str, name: str) -> None:
        """Refresh native handlers without breaking another handler's admitted calls."""
        assert self._changed is not None
        serving = asyncio.create_task(self._serve(scope, server_url, name))
        configuring: asyncio.Task[None] | None = None
        changed: asyncio.Task[bool] | None = None
        refresh_again = False
        try:
            while True:
                changed = asyncio.create_task(self._changed.wait())
                waiting = [serving, changed]
                if configuring is not None:
                    waiting.append(configuring)
                elif not scope.ready:
                    # Keep the originating link for replies from retiring handlers.
                    # Once its last call settles an empty offer has no work to serve.
                    pending = [task for task in scope.capability_calls if not task.done()]
                    if not pending:
                        self._changed.set()
                        return
                    waiting.extend(pending)
                done, _ = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
                if serving in done:
                    await serving
                    return
                if changed in done:
                    self._changed.clear()
                    with self._lock:
                        refresh = (
                            (self._reloading or configuring is not None)
                            and not self._closed
                            and not scope.closing
                            and self._origin == scope.origin
                            and self._link is not None
                            and scope.capability_updates
                            # A capability frame cannot change hello metadata or sign-in.
                            and computer_name(self._settings.get("name")) == name
                            and self._authorization.header(server_url) == self._serving_header
                        )
                    if not refresh:
                        self._changed.set()
                        return
                    if configuring is None:
                        configuring = asyncio.create_task(self._configure(scope, live=True))
                    else:
                        refresh_again = True
                else:
                    changed.cancel()
                    await asyncio.gather(changed, return_exceptions=True)
                if configuring is not None and configuring in done:
                    await configuring
                    if refresh_again:
                        refresh_again = False
                        configuring = asyncio.create_task(self._configure(scope, live=True))
                        continue
                    configuring = None
                    link = self._link
                    if link is not None:
                        await link.send(
                            {"type": "capabilities", "capabilities": sorted(scope.ready)}
                        )
                    with self._lock:
                        self._reloading = False
                    self._report()
        finally:
            owned = [task for task in (serving, configuring, changed) if task is not None]
            for task in owned:
                task.cancel()
            await asyncio.gather(*owned, return_exceptions=True)

    async def _configure(self, scope: ExecutionScope, *, live: bool = False) -> None:
        with self._lock:
            if self._closed or scope.closing or self._origin != scope.origin:
                return
            # A re-grant can arrive before the worker observes a revocation.
            # Retire the previous handler even if its replacement is enabled.
            revoked, scope.revoked = scope.revoked, set()
            declarations = dict(self._capabilities)
            revision = self._catalog_revision
            enabled = {
                name
                for name, allowed in enabled_grants(
                    self._settings, self._origin, declarations
                ).items()
                if allowed and self._available[name]
            }
        errors = await scope.configure(
            declarations,
            enabled,
            revoked=revoked,
            voice=self._voice,
            emit_event=self._emit,
            retirement_timeout=RETIREMENT_TIMEOUT,
        )
        with self._lock:
            # Readiness may have finished after a server switch or grant revocation.
            if scope.closing or self._closed or self._origin != scope.origin:
                return
            for name in scope.revoked:
                errors.pop(name, None)
            self._capability_errors = errors
            scope.catalog_revision = revision
            if self._catalog_revision == revision and not live:
                self._reloading = False
        self._report()
        if not scope.handlers and errors and not live:
            raise SharingError(
                "computer_capability_unavailable", "The shared capabilities are unavailable"
            )

    async def _serve(self, scope: ExecutionScope, server_url: str, name: str) -> None:
        with self._lock:
            if self._origin != scope.origin or self._closed or scope.closing:
                return
            selection = self._selection
        header = self._authorization.header(server_url)
        self._serving_header = header
        try:
            async with self._connector(server_url, header) as socket:
                offered_revision = scope.catalog_revision
                welcome = await handshake(socket, scope, name)
                with self._lock:
                    if self._closed or scope.closing:
                        return
                    server_instance = welcome["server_instance"]
                    registered_id = welcome.get("registered_id", scope.identity.computer_id)
                    if registered_id != scope.identity.computer_id:
                        scope.identity = self._identities.assign_computer_id(
                            scope.origin, scope.identity, registered_id
                        )
                        if scope.server_instance is not None:
                            raise _ServerRestartedError()
                    if (
                        scope.server_instance is not None
                        and scope.server_instance != server_instance
                    ):
                        raise _ServerRestartedError()
                    scope.server_instance = server_instance
                    scope.capability_updates = welcome.get("capability_updates") == 1
                    if not scope.capability_updates and offered_revision != self._catalog_revision:
                        # Reload completed while an old server was handshaking.
                        # It has admitted no calls; reconnect with the new offer
                        # before publishing this link as usable.
                        self._wake()
                        return
                    scope.connection += 1
                    self._welcomes += 1
                    link = NativeLink(
                        socket, scope, binary_results=welcome.get("binary_results") is True
                    )
                    self._link = link
                self._set_connection(True, None, selection=selection)
                await link.serve(self._call)
        except Exception as error:
            refusal = _access_refusal(error)
            if refusal == "auth_required" and self._authorization.rejected(server_url, header):
                # The refused credential was already replaced.
                self._wake()
            elif refusal in {"auth_required", "access_denied"}:
                self._refused_selection = selection
            elif refusal == "devices_unavailable":
                headers = getattr(getattr(error, "response", None), "headers", {})
                delay = max(30.0, retry_after_seconds(headers) or 0.0)
                self._retry_at[scope.origin] = monotonic() + delay
            raise
        finally:
            self._link = None
            scope.connection += 1
            self._set_connection(False, self._error_code)
            await settle_before_cancelling(scope.disconnect())

    async def _call(self, link: NativeLink, request: dict[str, Any]) -> None:
        scope = link.scope
        call_id = request["id"]
        starting_terminal = False
        try:
            if self._link is not link or scope is not self._scope:
                return
            capability, operation, params = (
                request.get("capability"),
                request.get("operation"),
                request.get("params"),
            )
            handler = scope.handlers.get(capability) if isinstance(capability, str) else None
            read_only = isinstance(operation, str) and operation in getattr(
                handler, "read_only_operations", ()
            )
            with self._lock:
                grants = enabled_grants(self._settings, self._origin, self._capabilities)
                if (
                    self._origin != scope.origin
                    or scope.closing
                    or not isinstance(capability, str)
                    or capability in scope.revoked
                    or not grants.get(capability, False)
                    or capability not in scope.declarations
                    or capability not in scope.ready
                    or capability not in self._capabilities
                    or scope.declarations[capability].identity
                    != self._capabilities[capability].identity
                ):
                    raise SharingError(
                        "computer_capability_not_shared",
                        "This capability is not shared; nothing was done",
                    )
                if (self._quiescing or self._switching_server) and not read_only:
                    raise SharingError(
                        "computer_closing",
                        "The Desktop is closing, restarting or switching servers; nothing was done",
                    )
                if self._disabling_terminal and capability == "terminal" and operation == "start":
                    raise SharingError(
                        "computer_closing", "Terminal sharing is being turned off; nothing was done"
                    )
                if capability == "terminal" and operation == "start":
                    self._starting_terminals += 1
                    starting_terminal = True
            if handler is None:
                raise SharingError(
                    "computer_capability_not_shared",
                    "This capability is not shared; nothing was done",
                )
            if not isinstance(operation, str) or not operation or not isinstance(params, dict):
                raise SharingError(
                    "invalid_arguments",
                    "The operation and its parameters are required; nothing was done",
                )
            try:
                result = await handler.execute(operation, params)
            except SystemExit as error:
                raise RuntimeError("Native capability called sys.exit()") from error
            if not isinstance(result, dict):
                raise TypeError("A computer capability returned an invalid result")
            await link.result(call_id, result)
        except Exception as error:
            code = getattr(error, "code", getattr(error, "error_code", None))
            if not isinstance(code, str) or not ERROR_CODE.fullmatch(code):
                code = "computer_execution_error"
                message = (
                    "The computer operation failed; its effects are unknown. "
                    "Check the current state before repeating it."
                )
                logger.error("Computer operation failed (error_type=%s)", type(error).__name__)
            else:
                message = str(error)
            await link.failure(call_id, code, message)
        finally:
            # Pending requests remain deduplicated even while newer requests
            # exhaust the bounded history of completed operations.
            scope.seen_order.append(call_id)
            if len(scope.seen_order) > MAX_REMEMBERED_CALLS:
                scope.seen.discard(scope.seen_order.popleft())
            if starting_terminal:
                with self._lock:
                    self._starting_terminals -= 1
            self._report()

    def _emit(
        self,
        scope: ExecutionScope,
        capability: str,
        declaration: NativeCapability,
        event: str,
        data: dict[str, Any],
    ) -> None:
        async def deliver(link: NativeLink) -> None:
            # The grant or the link can change between queuing the event and
            # running this Task. Check both just before sending.
            with self._lock:
                current = self._capabilities.get(capability)
                if (
                    self._closed
                    or self._link is not link
                    or self._scope is not scope
                    or scope.closing
                    or capability in scope.revoked
                    or scope.declarations.get(capability) is not declaration
                    or capability not in scope.ready
                    or current is None
                    or current.identity != declaration.identity
                ):
                    return
            await link.send(
                {"type": "event", "capability": capability, "event": event, "data": data},
            )

        def schedule(link: NativeLink) -> None:
            task = asyncio.create_task(deliver(link))
            scope.calls.add(task)
            task.add_done_callback(scope.calls.discard)

        with self._lock:
            if self._loop is not None and self._link is not None:
                with contextlib.suppress(RuntimeError):
                    self._loop.call_soon_threadsafe(schedule, self._link)

    async def _close_scope(self) -> None:
        scope = self._scope
        if scope is None:
            return
        self._link = None
        scope.connection += 1
        await scope.close()
        with self._lock:
            self._scope = None

    def _set_connection(
        self, connected: bool, error_code: str | None, *, selection: int | None = None
    ) -> None:
        with self._lock:
            if selection is not None and selection != self._selection:
                return
            previous = self._connected, self._error_code
            self._connected, self._error_code = connected, error_code
        if previous == (connected, error_code):
            return
        if connected:
            logger.info("Desktop computer connected")
        elif error_code and previous[1] != error_code:
            logger.warning("Desktop computer unavailable (code=%s)", error_code)
        self._report()

    def _report(self) -> None:
        status = self.status()
        with self._lock:
            if status == self._last_status:
                return
            self._last_status = status
        self._publish(status)


class _ServerRestartedError(Exception):
    pass


def _access_refusal(error: Exception) -> str | None:
    response = getattr(error, "response", None)
    received = getattr(error, "rcvd", None)
    status = getattr(response, "status_code", None) or getattr(received, "code", None)
    if status in (401, 4401):
        return "auth_required"
    if status in (403, 4403):
        return "access_denied"
    if status in (503, 4503):
        return "devices_unavailable"
    return None


def _connection_error(error: Exception) -> str:
    if refusal := _access_refusal(error):
        return refusal
    code = getattr(error, "error_code", None)
    return code if isinstance(code, str) and ERROR_CODE.fullmatch(code) else "computer_disconnected"

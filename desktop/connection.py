"""In-window server selection and sign-in for the vBot pywebview Desktop accessor.

The Desktop owns a small native connection screen instead of a dead-end error
page: it lists the remembered servers, lets the user add/select one, and
auto-connects to the last-used target on launch. Every failure (unreachable
server, non-vBot server, missing WebUI, invalid target, refused sign-in) lands
the user back on the *same* interactive screen with the failed target
prefilled, so there is never a page the user cannot recover from.

Remembered servers live in :mod:`desktop.servers`; connection outcome and
pending-attempt records live in :mod:`desktop.connection_types`. This controller
owns navigation and the shared-lock state machine across native launch connects,
page-started switches, sign-in landings and pairing.

A server in the access mode ``authenticated`` needs a sign-in
(:mod:`desktop.access`): the window opens a login ticket, whose redemption gives
the WebView its cookie and redirects to ``/``, and then loads the WebUI with the
Desktop's parameters. Without a credential the connection screen offers
pairing: it names the server's origin and the device name the server will see,
which the user may edit, and only the user's "Get a code" asks the server for a
code (:meth:`ConnectionController.start_pairing`). The code shows until the
pairing is approved, denied or expires, or the user cancels it. A connect a
server's page starts never pairs: the window goes to :data:`state.SIGN_IN_PAGE` and
then shows the connection screen with the offer. A ticket never reaches page
JavaScript either: such a connect returns :data:`state.SIGN_IN_PAGE`, and the
controller opens the ticket once that page has loaded
(:meth:`ConnectionController.page_loaded`).

The connection screen carries a key that only it knows
(:attr:`ConnectionController.screen_key`); the bridge methods that connect,
pair or forget a sign-in require it, so a server's page cannot call them.

pywebview is imported lazily (like the rest of ``desktop/``) so the backend test
gate never requires the optional GUI package; tests inject a fake window.
"""

from __future__ import annotations

import logging
import secrets
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlencode, urlsplit
from uuid import uuid4

from desktop import connection_types as state
from desktop import servers
from desktop._windows import url_origin
from desktop.access import TICKET_PATH_PREFIX, AccessFailure, ServerAccess
from desktop.connection_screen import (
    STATUS_PAIRING_DENIED,
    STATUS_PAIRING_EXPIRED,
    STATUS_PAIRING_REQUIRED,
    STATUS_SIGN_IN_FAILED,
    STATUS_SWITCH_CANCELLED,
    PairingOffer,
    PairingView,
    build_connection_html,
)
from desktop.probe import (
    ACCESS_MODE_AUTHENTICATED,
    ACCESSOR_QUERY_PARAM,
    PROBE_INVALID_TARGET,
    PROBE_SERVER_UNREACHABLE,
    PROBE_WEBUI_AVAILABLE,
    DesktopProbeResult,
    DesktopTarget,
    probe_target,
)
from desktop.server_address import ServerAddress, parse_server_address
from desktop.window import SessionLink

logger = logging.getLogger("vbot.desktop.connection")

DESKTOP_SESSION_QUERY_PARAM = "desktop_session"
# The WebUI opens this Session once it has loaded and removes both parameters.
OPEN_AGENT_QUERY_PARAM = "open_agent"
OPEN_SESSION_QUERY_PARAM = "open_session"
LAUNCH_WAIT_SECONDS = 60.0
"""How long the launch connect keeps trying a server that is unreachable."""
LAUNCH_RETRY_SECONDS = 0.25
"""How often a waiting launch connect starts another attempt.

A loopback attempt fails within 0.2 s (``LOOPBACK_CONNECT_TIMEOUT_SECONDS``), so a
short interval lets the window connect soon after a starting server answers.
"""
SIGN_IN_LANDING_SECONDS = 60.0
"""How long a window sign-in may take to land: a login ticket's validity."""
# close() waits this long for a background connect step to stop. It never
# touches the window once ended, so a longer request in flight may finish on its own.
_CLOSE_JOIN_SECONDS = 1.0
_PAIRING_FAILURES = {"denied": STATUS_PAIRING_DENIED, "expired": STATUS_PAIRING_EXPIRED}


class ConnectionController:
    """Drive the launch connect, server switches and sign-in on one live pywebview window.

    The controller owns no window at construction time — the entrypoint creates
    the ``Window`` and hands it over via :meth:`attach_window` (the bridge is
    wired before the GUI loop exists, so the window arrives later). Every
    connect probes the target with the shared :func:`probe_target` and signs in
    through ``access`` when the server is in the access mode ``authenticated``:
    the launch connect (:meth:`launch_connect`, :meth:`auto_connect`) navigates
    the window itself, a connect the user starts (:meth:`prepare_connect`)
    returns the outcome for its calling document to apply. The entrypoint wires
    :meth:`page_loaded` to the window's ``loaded`` event.
    """

    def __init__(
        self,
        *,
        settings_file: Path | None = None,
        window: state.WindowProtocol | None = None,
        probe: Callable[[DesktopTarget], DesktopProbeResult] | None = None,
        access: ServerAccess | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings_file = settings_file
        self._window = window
        self._probe = probe
        self._access = access
        self._clock = clock
        # WebView2 reuses this persistent profile across Desktop restarts. A
        # launch-specific document URL prevents a previously cached SPA entry
        # from selecting an obsolete content-hashed asset bundle after an update.
        self._desktop_session_id = uuid4().hex
        # Notified with the base WebUI URL on every successful connect, so the
        # voice worker follows the window's active server (wired to the bridge in
        # the launcher — the controller stays decoupled from the voice stack).
        self._active_server_listener: Callable[[str], None] | None = None
        self._server_change_guard: Callable[[str], AbstractContextManager[bool]] | None = None
        # What the window was last sent to. Read from the GUI thread (WebView2
        # permission requests) and the ``loaded`` event, so it has its own short
        # lock, never held while the window is driven.
        self._window_lock = threading.Lock()
        self._active_address: ServerAddress | None = None
        self._landing: state._Landing | None = None
        self._offer: state._Offer | None = None
        # Only the connection screen carries it: bridge calls that connect,
        # pair or forget a sign-in must come from that screen.
        self._screen_key = secrets.token_urlsafe(32)
        # Set once a lost sign-in of the active server was handled; reset by the
        # next connect, so repeated refusals never loop the window.
        self._lost_handled = False
        # The launch connect or pairing until its outcome is applied. A connect
        # the user starts and close() end it under this lock, so a late outcome
        # never replaces what the user chose. Never taken on the GUI thread.
        self._lock = threading.Lock()
        self._pending: state._LaunchConnect | state._PairingWait | None = None
        self._connect_revision = 0
        self._choosing = False
        self._worker: threading.Thread | None = None
        self._closed = False
        if access is not None:
            access.set_sign_in_lost_listener(self._sign_in_lost)

    def attach_window(self, window: state.WindowProtocol) -> None:
        """Bind the live pywebview window the controller navigates."""

        self._window = window

    @property
    def screen_key(self) -> str:
        """The key the connection screen sends with connect, pairing and forget calls."""

        return self._screen_key

    def is_screen(self, key: Any) -> bool:
        """Whether a bridge call carries the connection screen's key."""

        return isinstance(key, str) and secrets.compare_digest(key, self._screen_key)

    def connection_screen_html(self) -> str:
        """The connection screen with no inline error, for the window's first content."""

        return self._connection_html(None)

    def set_active_server_listener(self, listener: Callable[[str], None] | None) -> None:
        """Register a callback invoked with the base URL on each successful connect."""

        self._active_server_listener = listener

    def active_server_url(self) -> str | None:
        """Return the base URL of the last successfully prepared connection."""

        with self._window_lock:
            return self._active_address.url if self._active_address is not None else None

    def set_server_change_guard(self, guard: Callable[[str], AbstractContextManager[bool]]) -> None:
        """Guard the actual activation, after probing and sign-in have succeeded."""
        self._server_change_guard = guard

    def active_target(self) -> tuple[str, int] | None:
        """Return the ``(host, port)`` of the last successfully prepared connection.

        ``host`` is the ``https://`` address for an HTTPS server, as every
        ``(host, port)`` surface takes it.
        """

        with self._window_lock:
            address = self._active_address
        return (address.bridge_host, address.port) if address is not None else None

    # -- Remembered-servers surface (delegates to the module operations) -----

    def list_servers(self) -> list[servers.ServerEntry]:
        """Return the remembered servers in stored order."""

        return servers.list_servers(self._settings_file)

    def describe_servers(self) -> list[dict[str, Any]]:
        """Return the remembered servers for bridge callers.

        Each entry is :meth:`servers.ServerEntry.to_bridge` plus ``active`` (the window's
        server) and ``signed_in`` (a device token is stored for it).
        """

        with self._window_lock:
            active = self._active_address.origin if self._active_address is not None else None
        return [
            {
                **entry.to_bridge(),
                "removal_key": list(entry.key),
                "active": entry.address.origin == active,
                "signed_in": self._signed_in(entry.address),
            }
            for entry in self.list_servers()
        ]

    def add_server(self, host: str, port: Any, label: str | None = None) -> servers.ServerEntry:
        """Remember a server, keyed by scheme, host and port."""

        return servers.add_server(host, port, label, settings_file=self._settings_file)

    def remove_server(
        self,
        host: str,
        port: Any,
        *,
        removal_key: list[Any] | None = None,
        guard: Callable[[servers.ServerEntry], AbstractContextManager[None]] | None = None,
    ) -> bool:
        """Forget a remembered server, its sharing grants and its stored sign-in."""

        target = servers.removal_target(host, port, settings_file=self._settings_file)
        if target is None or (removal_key is not None and removal_key != list(target.key)):
            return False
        with guard(target) if guard else nullcontext():
            if not servers.remove_server(
                host, port, settings_file=self._settings_file, expected=target
            ):
                return False
            address = target.validated_address
            if address is not None:
                self.forget_sign_in(address.bridge_host, address.port)
            return True

    def forget_sign_in(self, host: str, port: Any) -> bool:
        """Forget the stored sign-in of a server; reports whether one was stored.

        The window does not pair again by itself for a server whose sign-in the
        user forgot; the next connect to it does.
        """

        address = parse_server_address(host, port)
        if self._access is None:
            return False
        with self._window_lock:
            if self._active_address is not None and self._active_address.origin == address.origin:
                self._lost_handled = True
        return self._access.forget(address)

    def resolve_last_used(self) -> servers.ServerEntry | None:
        """Resolve the launch target (last-used, else first remembered, else None)."""

        return servers.resolve_last_used(self._settings_file)

    # -- Navigation ----------------------------------------------------------

    def launch_connect(
        self,
        host: str,
        port: Any,
        label: str | None = None,
        *,
        open_session: SessionLink | None = None,
        location: str | None = None,
    ) -> DesktopProbeResult:
        """Connect the window at launch, waiting for a server that is unreachable.

        On a successful probe the server is remembered (carrying ``label``) and
        marked last-used, and the window loads the WebUI with the
        ``accessor=desktop`` marker (signed in first when the server needs it);
        ``open_session`` adds the ``open_agent`` / ``open_session`` parameters,
        so the WebUI opens that Session once loaded, and ``location`` (a URL
        fragment such as ``#settings``, restored after a Desktop restart) opens
        that place of the WebUI.

        While the server is unreachable (still starting, for example), the
        connection screen shows a waiting state for the target and a background
        thread starts another attempt about every :data:`LAUNCH_RETRY_SECONDS`
        for up to :data:`LAUNCH_WAIT_SECONDS`; a success then connects exactly as
        a first one would. A server that needs pairing shows its code on the
        connection screen and connects once the pairing is approved. Any other
        failure, and an unreachable server at the deadline, shows the connection
        screen with the failed target prefilled and an inline error, so the user
        corrects the target in place. A connect the user starts
        (:meth:`prepare_connect`) or :meth:`close` ends the launch connect: its
        outcome then never replaces the window's content.

        Returns the first attempt's probe result; ``server_unreachable`` means
        the launch connect goes on waiting.
        """

        launch = state._LaunchConnect(
            target=self._build_target(host, port),
            label=label,
            open_session=open_session,
            location=location,
            started=self._clock(),
        )
        return self._connect_launch(launch)

    def _connect_launch(
        self, launch: state._LaunchConnect, *, revision: int | None = None
    ) -> DesktopProbeResult:
        """Admit a launch or still-current sign-in recovery before probing."""
        with self._lock:
            if self._closed or (revision is not None and revision != self._connect_revision):
                return DesktopProbeResult(STATUS_SWITCH_CANCELLED, launch.target)
            self._end_pending_locked()
            self._pending = launch
        attempt = self._attempt(launch.target, self._app_path(launch.open_session))
        with self._lock:
            if self._pending is not launch:
                return attempt.result
            if attempt.result.status != PROBE_SERVER_UNREACHABLE:
                self._pending = None
                self._finish_launch(launch, attempt)
                return attempt.result
            launch.waiting = True
            logger.info(
                "Desktop waiting for %s to answer (timeout=%ds)",
                launch.target.display,
                LAUNCH_WAIT_SECONDS,
            )
            self._show_connection_screen(probe_result=None, waiting_for=launch.target)
            self._start_worker(self._keep_trying, launch, "vbot-desktop-launch-wait")
        return attempt.result

    def auto_connect(self, *, open_session: SessionLink | None = None) -> DesktopProbeResult | None:
        """Launch entry point without a target: :meth:`launch_connect` to the last-used one.

        First run (nothing remembered) opens the connection screen with no
        inline error and returns ``None`` (a given ``open_session`` is dropped
        with it).
        """

        entry = self.resolve_last_used()
        if entry is None:
            if open_session is not None:
                logger.info(
                    "No server is remembered; Session %s of %s is not opened",
                    open_session.session,
                    open_session.agent,
                )
            self.show_connection_screen()
            return None
        return self.launch_connect(
            entry.address.bridge_host, entry.port, entry.label, open_session=open_session
        )

    def prepare_connect(
        self,
        host: str,
        port: Any,
        label: str | None = None,
        *,
        on_screen: bool = False,
        document_is_current: Callable[[], bool] | None = None,
    ) -> state.PreparedConnection:
        """Probe, sign in and persist a target the user chose, without replacing the document.

        One attempt, never waiting: successful attempts are remembered, marked
        last-used, and announced to the active-server listener exactly like
        :meth:`launch_connect`, but navigation is returned as data. Failed
        attempts carry the inline error copy. This is the bridge-safe seam:
        pywebview can deliver the payload to JavaScript before that document
        applies the outcome. A server that needs pairing returns the offer
        (``offer``, also as error copy) when ``on_screen`` (the connection
        screen calls); a server's page is sent to :data:`state.SIGN_IN_PAGE`
        instead, where the window shows the connection screen with the offer.
        It ends the launch connect and a pending pairing first, so the user's
        choice wins.
        """

        with self._user_choice() as (revision, _):
            target = self._build_target(host, port)
            attempt = self._attempt(target, self._app_path(None))
            with self._lock:
                if (
                    self._closed
                    or revision != self._connect_revision
                    or (document_is_current is not None and not document_is_current())
                ):
                    return state._failed(attempt.result, STATUS_SWITCH_CANCELLED)
                prepared = self._settle(
                    target, attempt, label, document_is_current=document_is_current
                )
                if prepared.offer is None or on_screen:
                    return prepared
                with self._window_lock:
                    if self._offer is not None:
                        self._offer.screen_due = self._clock() + SIGN_IN_LANDING_SECONDS
                return replace(prepared, offer=None, navigation_url=state.SIGN_IN_PAGE)

    def start_pairing(self, host: str, port: Any, name: Any = None) -> state.PreparedConnection:
        """Ask the server for a pairing code with the device ``name`` the user confirmed.

        Only the connection screen calls this, after it offered the server. The
        returned ``pairing`` holds the code; the window connects once the
        pairing is approved (to the Session and place the offered connect was
        for) and the screen shows a pairing that fails.
        """

        with self._user_choice() as (revision, offer):
            target = self._build_target(host, port)
            address = target.address
            if address is None or self._access is None:
                return state._failed(
                    DesktopProbeResult(PROBE_INVALID_TARGET, target), PROBE_INVALID_TARGET
                )
            result = DesktopProbeResult(PROBE_WEBUI_AVAILABLE, target, ACCESS_MODE_AUTHENTICATED)
            if offer is not None and offer.target.address != address:
                offer = None
            try:
                request = self._access.start_pairing(address, name)
            except AccessFailure as exc:
                logger.warning("Desktop pairing with %s failed to start (%s)", address.display, exc)
                return state._failed(result, exc.error_code)
            view = PairingView(
                code=request.code, server=address.display, origin=address.origin, target=target
            )
            logger.info("Desktop waiting for %s to approve its pairing", address.display)
            wait = state._PairingWait(
                request,
                target,
                offer.label if offer is not None else None,
                offer.open_session if offer is not None else None,
                offer.location if offer is not None else None,
                on_screen=True,
            )
            with self._lock:
                if self._closed or revision != self._connect_revision:
                    return state._failed(result, STATUS_SWITCH_CANCELLED)
                self._wait_for_pairing_locked(wait)
            return state.PreparedConnection(
                result=result,
                failure=STATUS_PAIRING_REQUIRED,
                error_title=view.title,
                error_body=view.body,
                pairing=view,
            )

    def cancel_pairing(self) -> bool:
        """End a pairing waiting for approval; reports whether one was waiting.

        The window keeps what it shows; the connection screen hides the code itself.
        """

        with self._lock:
            if not isinstance(self._pending, state._PairingWait):
                return False
            self._end_pending_locked()
        logger.info("Desktop pairing cancelled")
        return True

    def page_loaded(self) -> None:
        """Continue a window sign-in once the window loaded a page (pywebview ``loaded``).

        A connect the page started is signed in when the page it was sent to
        (:data:`state.SIGN_IN_PAGE`) has loaded: the window opens the ticket. The
        ticket redirects to the WebUI with the Desktop's parameters, and a URL
        fragment the ticket URL carries stays with that redirect. A window the
        server sent to another page loads the WebUI page itself. A ticket the
        server refused shows the connection screen. Any other page is left
        alone.
        """

        with self._lock:
            window = self._window
            if self._closed or window is None:
                return
            with self._window_lock:
                if self._landing is None and (
                    self._offer is None or self._offer.screen_due is None
                ):
                    return
            revision = self._connect_revision
        # pywebview may wait for the next loaded event when navigation has already begun.
        try:
            url = window.get_current_url()
        except Exception:
            logger.debug("The Desktop window has no current URL", exc_info=True)
            return
        with self._lock:
            if revision == self._connect_revision:
                self._continue_sign_in(window, url)

    def _continue_sign_in(self, window: state.WindowProtocol, url: str | None) -> None:
        blank = url in (None, state.SIGN_IN_PAGE)
        with self._window_lock:
            offer = self._offer
            landing = self._landing
        if offer is not None and offer.screen_due is not None:
            if blank:
                if self._clock() > offer.screen_due:
                    self._show_connection_screen(
                        DesktopProbeResult(STATUS_SIGN_IN_FAILED, offer.target)
                    )
                else:
                    self._show_connection_screen(probe_result=None, offer=offer.view)
            return
        if landing is None:
            return
        if not landing.redeeming:
            if not blank:
                return
            if self._clock() > landing.expires_at:
                step = "refused"
            else:
                landing.redeeming = True
                step = "ticket"
        else:
            if url is None or url_origin(url) != landing.address.origin:
                return
            with self._window_lock:
                self._landing = None
            parts = urlsplit(url)
            if parts.path.startswith(TICKET_PATH_PREFIX):
                step = "refused"
            elif self._clock() > landing.expires_at or parse_qs(parts.query).get(
                DESKTOP_SESSION_QUERY_PARAM
            ) == [self._desktop_session_id]:
                return
            else:
                step = "app"
        if step == "ticket":
            window.load_url(landing.ticket_url)
        elif step == "refused":
            logger.warning("%s did not accept the window's sign-in", landing.address.display)
            target = DesktopTarget.for_address(landing.address)
            self._show_connection_screen(DesktopProbeResult(STATUS_SIGN_IN_FAILED, target))
        else:
            window.load_url(landing.app_url)

    def close(self) -> None:
        """End the launch connect and a pending pairing for good; the window is closing.

        A background step that is still running stops without touching the window.
        """

        self._end_pending("closed")
        thread = self._worker
        if thread is not None and thread is not threading.current_thread():
            thread.join(_CLOSE_JOIN_SECONDS)

    def is_active_server(self, host: str, port: Any) -> bool:
        """Whether ``host:port`` (or an ``https://`` address) is the window's server."""

        try:
            origin = parse_server_address(host, port).origin
        except ValueError:
            return False
        with self._window_lock:
            return self._active_address is not None and self._active_address.origin == origin

    def show_connection_screen(self) -> None:
        """Render the connection screen with no inline error."""

        self._show_connection_screen(probe_result=None)

    # -- Internal ------------------------------------------------------------

    def _build_target(self, host: Any, port: Any) -> DesktopTarget:
        """Validate host/port into a :class:`DesktopTarget`, carrying any error.

        Invalid values are folded into ``configuration_error`` so the probe
        classifies them as an invalid target and the UI can keep the attempted
        values visible without a bridge exception.
        """

        try:
            address = parse_server_address(host, port)
        except ValueError as exc:
            return DesktopTarget(
                host=str(host or ""),
                port=_display_port(port),
                url="",
                configuration_error=str(exc),
            )
        return DesktopTarget.for_address(address)

    def _attempt(self, target: DesktopTarget, landing: str, *, pair: bool = True) -> state._Attempt:
        """Probe the target; sign in when its server is in the access mode ``authenticated``.

        The sign-in's ticket lands on ``landing`` (:meth:`_app_path`). Without a
        credential the attempt says the server needs pairing, unless ``pair`` is
        false (a sign-in right after an approved pairing must not pair again).
        """

        address = target.address
        with (
            self._access.client(address)
            if self._probe is None and self._access is not None and address is not None
            else nullcontext(None)
        ) as client:
            result = self._probe(target) if self._probe else probe_target(target, client=client)
            if (
                self._access is None
                or address is None
                or result.status != PROBE_WEBUI_AVAILABLE
                or result.access_mode != ACCESS_MODE_AUTHENTICATED
            ):
                return state._Attempt(result)
            sign_in = self._access.sign_in(address, landing, client=client)
        if sign_in.ticket_path is not None:
            return state._Attempt(result, ticket_path=sign_in.ticket_path)
        if sign_in.error_code is not None:
            return state._Attempt(result, failure=sign_in.error_code)
        if not sign_in.pairing_required:
            return state._Attempt(result)
        if not pair:
            return state._Attempt(result, failure=STATUS_SIGN_IN_FAILED)
        return state._Attempt(result, pair=True)

    def _keep_trying(self, launch: state._LaunchConnect) -> None:
        """Try the launch target again until it answers, the deadline passes or it ends."""

        deadline = launch.started + LAUNCH_WAIT_SECONDS
        attempt_started = launch.started
        try:
            # An attempt can take the whole probe timeout; the next one still
            # starts about a retry interval after the previous one started.
            while not launch.stop.wait(
                max(0.0, attempt_started + LAUNCH_RETRY_SECONDS - self._clock())
            ):
                attempt_started = self._clock()
                attempt = self._attempt(launch.target, self._app_path(launch.open_session))
                with self._lock:
                    if self._pending is not launch:
                        return
                    if (
                        attempt.result.status == PROBE_SERVER_UNREACHABLE
                        and self._clock() < deadline
                    ):
                        logger.debug(
                            "Desktop launch target %s is still unreachable",
                            launch.target.display,
                        )
                        continue
                    self._pending = None
                    self._finish_launch(launch, attempt)
                    return
        except Exception:
            logger.exception(
                "Desktop launch connect to %s stopped unexpectedly", launch.target.display
            )

    def _finish_launch(self, launch: state._LaunchConnect, attempt: state._Attempt) -> None:
        """Apply the launch connect's outcome to the window (under the lock)."""

        waited = self._clock() - launch.started if launch.waiting else None
        prepared = self._settle(
            launch.target,
            attempt,
            launch.label,
            open_session=launch.open_session,
            location=launch.location,
            waited=waited,
        )
        if prepared.offer is not None:
            self._show_connection_screen(probe_result=None, offer=prepared.offer)
            return
        self._apply(prepared)

    def _wait_for_pairing_locked(self, wait: state._PairingWait) -> None:
        """Make ``wait`` the pending step and poll for its outcome in the background."""

        self._end_pending_locked()
        if self._closed:
            return
        self._pending = wait
        self._start_worker(self._await_pairing, wait, "vbot-desktop-pairing")

    def _await_pairing(self, wait: state._PairingWait) -> None:
        """Wait for the pairing's outcome; connect once approved, else report it."""

        access = self._access
        if access is None:
            return
        try:
            outcome = access.await_pairing(wait.request, wait.stop)
            if wait.stop.is_set():
                return
            attempt = (
                self._attempt(wait.target, self._app_path(wait.open_session), pair=False)
                if outcome.status == "approved"
                else None
            )
            with self._lock:
                if self._pending is not wait:
                    return
                self._pending = None
                if attempt is not None:
                    try:
                        prepared = self._settle(
                            wait.target,
                            attempt,
                            wait.label,
                            open_session=wait.open_session,
                            location=wait.location,
                        )
                    except (OSError, ValueError) as error:
                        # No bridge caller is waiting for this background outcome.
                        logger.warning(
                            "Desktop server switch after pairing failed (%s)", type(error).__name__
                        )
                        prepared = state._failed(attempt.result, STATUS_SWITCH_CANCELLED)
                    if prepared.navigation_url is not None or wait.on_screen:
                        self._apply(prepared)
                    return
                failure = _PAIRING_FAILURES.get(outcome.status, outcome.error_code)
                if failure is not None and wait.on_screen:
                    self._show_connection_screen(DesktopProbeResult(failure, wait.target))
        except Exception:
            logger.exception("Desktop pairing with %s stopped unexpectedly", wait.target.display)

    def _apply(self, prepared: state.PreparedConnection) -> None:
        """Navigate the window to a prepared outcome, or show its failure."""

        if prepared.ticket_url is not None:
            with self._window_lock:
                if self._landing is not None:
                    self._landing.redeeming = True
            self._navigate_url(prepared.ticket_url)
        elif prepared.navigation_url is not None:
            self._navigate_url(prepared.navigation_url)
        else:
            self._show_connection_screen(replace(prepared.result, status=prepared.status))

    def _settle(
        self,
        target: DesktopTarget,
        attempt: state._Attempt,
        label: str | None,
        *,
        open_session: SessionLink | None = None,
        location: str | None = None,
        waited: float | None = None,
        document_is_current: Callable[[], bool] | None = None,
    ) -> state.PreparedConnection:
        """Remember and announce a successful connect, or describe the failure inline."""

        result = attempt.result
        waited_note = "" if waited is None else f" (waited={waited:.0f}s)"
        address = target.address
        if result.status != PROBE_WEBUI_AVAILABLE or address is None:
            logger.warning(
                "Desktop connection to %s failed (%s)%s",
                target.display,
                result.status,
                waited_note,
            )
            return state._failed(result, result.status)

        try:
            self._remember(address, label)
        except (OSError, ValueError) as error:
            logger.warning("Could not remember the Desktop server (%s)", type(error).__name__)
        if attempt.failure is not None:
            logger.warning(
                "Desktop sign-in to %s failed (%s)%s", address.display, attempt.failure, waited_note
            )
            return state._failed(result, attempt.failure)
        if attempt.pair:
            offer = PairingOffer(
                server=address.display,
                origin=address.origin,
                name=self._access.device_name if self._access is not None else "",
                target=target,
            )
            with self._window_lock:
                self._offer = state._Offer(offer, target, label, open_session, location)
            logger.info("Desktop offers to pair with %s", address.display)
            return state.PreparedConnection(
                result=result,
                failure=STATUS_PAIRING_REQUIRED,
                error_title=offer.title,
                error_body=offer.body,
                offer=offer,
            )

        base = address.url.rstrip("/")
        # A fragment of the ticket URL stays with the ticket's redirect.
        fragment = location or ""
        app_url = f"{base}{self._app_path(open_session)}{fragment}"
        ticket_url = (
            None if attempt.ticket_path is None else f"{base}{attempt.ticket_path}{fragment}"
        )
        landing = (
            None
            if ticket_url is None
            else state._Landing(
                address, ticket_url, app_url, self._clock() + SIGN_IN_LANDING_SECONDS
            )
        )
        if not self._activate(address, landing, document_is_current=document_is_current):
            return state._failed(result, STATUS_SWITCH_CANCELLED)
        logger.info(
            "Desktop connecting to %s%s%s",
            address.display,
            " (signing in)" if ticket_url is not None else "",
            waited_note,
        )
        if ticket_url is None:
            return state.PreparedConnection(result=result, navigation_url=app_url)
        return state.PreparedConnection(
            result=result, navigation_url=state.SIGN_IN_PAGE, ticket_url=ticket_url
        )

    def _app_path(self, open_session: SessionLink | None) -> str:
        """The WebUI page the window opens: ``/`` with the Desktop's query parameters."""

        path = _with_accessor_param("/", self._desktop_session_id)
        return path if open_session is None else _with_session_link(path, open_session)

    def _remember(self, address: ServerAddress, label: str | None) -> None:
        """Remember a server that answered; a connect without a name keeps the saved one."""

        servers.add_server(
            address.bridge_host,
            address.port,
            label,
            settings_file=self._settings_file,
            keep_label=True,
        )

    def _activate(
        self,
        address: ServerAddress,
        landing: state._Landing | None,
        *,
        document_is_current: Callable[[], bool] | None = None,
    ) -> bool:
        """Make ``address`` the window's server: last-used, active, and announced."""

        guard = (
            self._server_change_guard(address.url)
            if self._server_change_guard is not None
            else nullcontext(True)
        )
        with guard as allowed:
            if not allowed or (document_is_current is not None and not document_is_current()):
                return False
            try:
                servers.select_server(
                    address.bridge_host, address.port, settings_file=self._settings_file
                )
            except (OSError, ValueError) as error:
                with self._window_lock:
                    if (
                        self._active_address is not None
                        and self._active_address.origin != address.origin
                    ):
                        # Keep the current server's native work on a failed switch.
                        raise
                logger.warning(
                    "Could not save the last-used Desktop server (%s)", type(error).__name__
                )
            with self._window_lock:
                self._active_address = address
                self._landing = landing
                self._lost_handled = False
            self._notify_active_server(address.url)
            return True

    def _sign_in_lost(self, address: ServerAddress) -> None:
        """A server refused this Desktop's stored sign-in: sign the window in again, once.

        Only for the window's server, and only once until the next connect, so
        a server that keeps refusing never loops the window.
        """

        with self._lock:
            # A refusal from the previous server can arrive while probing or
            # pairing with its replacement. Never supersede that selection.
            if (
                self._closed
                or self._choosing
                or self._pending is not None
                or self._offer is not None
            ):
                return
            with self._window_lock:
                active = self._active_address
                if self._lost_handled or active is None or active.origin != address.origin:
                    return
                self._lost_handled = True
            revision = self._connect_revision
        logger.info(
            "%s refused this Desktop's sign-in; connecting the window again", address.display
        )
        threading.Thread(
            target=self._reconnect,
            args=(address, revision),
            name="vbot-desktop-sign-in",
            daemon=True,
        ).start()

    def _reconnect(self, address: ServerAddress, revision: int) -> None:
        try:
            self._connect_launch(
                state._LaunchConnect(
                    target=DesktopTarget.for_address(address),
                    label=None,
                    open_session=None,
                    location=None,
                    started=self._clock(),
                ),
                revision=revision,
            )
        except Exception:
            logger.exception("Desktop could not connect the window to %s again", address.display)

    @contextmanager
    def _user_choice(self) -> Iterator[tuple[int, state._Offer | None]]:
        revision, offer = self._end_pending("user_connect")
        try:
            yield revision, offer
        finally:
            with self._lock:
                if self._connect_revision == revision:
                    self._choosing = False

    def _end_pending(self, reason: str) -> tuple[int, state._Offer | None]:
        with self._lock:
            if reason == "closed":
                self._closed = True
            with self._window_lock:
                offer = self._offer
            pending = self._end_pending_locked()
            self._choosing = reason == "user_connect"
            revision = self._connect_revision
        if isinstance(pending, state._LaunchConnect) and pending.waiting:
            logger.info(
                "Desktop stopped waiting for %s (reason=%s)", pending.target.display, reason
            )
        elif isinstance(pending, state._PairingWait):
            logger.info(
                "Desktop stopped waiting for the pairing with %s (reason=%s)",
                pending.target.display,
                reason,
            )
        return revision, offer

    def _end_pending_locked(self) -> state._LaunchConnect | state._PairingWait | None:
        self._connect_revision += 1
        self._choosing = False
        with self._window_lock:
            self._landing = None
            self._offer = None
        pending, self._pending = self._pending, None
        if pending is not None:
            pending.stop.set()
        return pending

    def _start_worker(self, target: Callable[[Any], None], step: Any, name: str) -> None:
        self._worker = threading.Thread(target=target, args=(step,), name=name, daemon=True)
        self._worker.start()

    def _navigate_url(self, url: str) -> None:
        window = self._require_window()
        window.load_url(url)

    def _notify_active_server(self, url: str) -> None:
        """Tell the active-server listener (the voice worker) about a new server.

        The listener rebuilds a background worker, so a failure there must never
        break the window navigation that already succeeded — it is logged and
        swallowed. Passed the plain base URL, not the ``accessor=desktop`` window
        URL, since the worker composes its own ``/api/...`` paths from it.
        """

        if self._active_server_listener is None:
            return
        try:
            self._active_server_listener(url)
        except Exception:
            logger.warning("Active-server listener failed for %s", url, exc_info=True)

    def _show_connection_screen(
        self,
        probe_result: DesktopProbeResult | None,
        *,
        waiting_for: DesktopTarget | None = None,
        offer: PairingOffer | None = None,
    ) -> None:
        window = self._require_window()
        with self._window_lock:
            # The screen replaces the page a sign-in was waiting for.
            self._landing = None
            if self._offer is not None:
                self._offer.screen_due = None
        window.load_html(self._connection_html(probe_result, waiting_for=waiting_for, offer=offer))

    def _connection_html(
        self,
        probe_result: DesktopProbeResult | None,
        *,
        waiting_for: DesktopTarget | None = None,
        offer: PairingOffer | None = None,
    ) -> str:
        servers = self.list_servers()
        return build_connection_html(
            servers=servers,
            probe_result=probe_result,
            waiting_for=waiting_for,
            offer=offer,
            signed_in=[entry.address.origin for entry in servers if self._signed_in(entry.address)],
            screen_key=self._screen_key,
        )

    def _signed_in(self, address: ServerAddress) -> bool:
        return self._access is not None and self._access.signed_in(address)

    def _require_window(self) -> state.WindowProtocol:
        if self._window is None:
            raise RuntimeError("ConnectionController has no window attached")
        return self._window


def _with_accessor_param(url: str, desktop_session_id: str) -> str:
    """Mark a Desktop WebUI URL and make its document cache key launch-specific."""

    separator = "&" if "?" in url else "?"
    return (
        f"{url}{separator}{ACCESSOR_QUERY_PARAM}&{DESKTOP_SESSION_QUERY_PARAM}={desktop_session_id}"
    )


def _with_session_link(url: str, link: SessionLink) -> str:
    """Ask the WebUI behind ``url`` to open one Session once it has loaded."""

    separator = "&" if "?" in url else "?"
    query = urlencode(
        {OPEN_AGENT_QUERY_PARAM: link.agent, OPEN_SESSION_QUERY_PARAM: link.session},
        quote_via=quote,
    )
    return f"{url}{separator}{query}"


def _display_port(value: Any) -> int:
    """Return a safe form-prefill port for an invalid target."""

    try:
        return int(value)
    except TypeError, ValueError, OverflowError:
        return 0

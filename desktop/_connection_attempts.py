"""Resolve a single Desktop connection or pairing request without changing the window."""

from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import nullcontext
from typing import Any
from urllib.parse import quote, urlencode

from desktop import connection_types as state
from desktop.access import AccessFailure, ServerAccess
from desktop.connection_screen import STATUS_PAIRING_REQUIRED, STATUS_SIGN_IN_FAILED, PairingView
from desktop.probe import (
    ACCESS_MODE_AUTHENTICATED,
    ACCESSOR_QUERY_PARAM,
    PROBE_INVALID_TARGET,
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
SIGN_IN_LANDING_SECONDS = 60.0
"""How long a window sign-in may take to land: a login ticket's validity."""


class ConnectionAttempts:
    """Prepare navigation and sign-in outcomes for one launch-specific WebUI document."""

    def __init__(
        self,
        desktop_session_id: str,
        access: ServerAccess | None,
        probe: Callable[[DesktopTarget], DesktopProbeResult] | None,
        clock: Callable[[], float],
    ) -> None:
        self.session_id = desktop_session_id
        self._access = access
        self._probe = probe
        self._clock = clock

    def app_path(self, open_session: SessionLink | None) -> str:
        """Use the same landing path for a ticket and a direct WebUI navigation."""
        path = f"/?{ACCESSOR_QUERY_PARAM}&{DESKTOP_SESSION_QUERY_PARAM}={self.session_id}"
        if open_session is None:
            return path
        query = urlencode(
            {
                OPEN_AGENT_QUERY_PARAM: open_session.agent,
                OPEN_SESSION_QUERY_PARAM: open_session.session,
            },
            quote_via=quote,
        )
        return f"{path}&{query}"

    def connect(
        self, target: DesktopTarget, open_session: SessionLink | None, *, pair: bool = True
    ) -> state._Attempt:
        """Probe the target; sign in when its server is in the access mode ``authenticated``.

        The sign-in's ticket lands on ``landing`` (:meth:`app_path`). Without a
        credential the attempt says the server needs pairing, unless ``pair`` is
        false (a sign-in right after an approved pairing must not pair again).
        """

        landing = self.app_path(open_session)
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

    def request_pairing(
        self, target: DesktopTarget, name: Any, offer: state._Offer | None
    ) -> tuple[state.PreparedConnection, state._PairingWait | None]:
        """Keep the requested landing only for an offer from this same server."""
        address = target.address
        if address is None or self._access is None:
            return state._failed(
                DesktopProbeResult(PROBE_INVALID_TARGET, target), PROBE_INVALID_TARGET
            ), None
        result = DesktopProbeResult(PROBE_WEBUI_AVAILABLE, target, ACCESS_MODE_AUTHENTICATED)
        if offer is not None and offer.target.address != address:
            offer = None
        try:
            request = self._access.start_pairing(address, name)
        except AccessFailure as exc:
            logger.warning("Desktop pairing with %s failed to start (%s)", address.display, exc)
            return state._failed(result, exc.error_code), None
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
        )
        return state.PreparedConnection(
            result=result,
            failure=STATUS_PAIRING_REQUIRED,
            error_title=view.title,
            error_body=view.body,
            pairing=view,
        ), wait

    def navigation(
        self,
        address: ServerAddress,
        attempt: state._Attempt,
        open_session: SessionLink | None,
        location: str | None,
    ) -> tuple[state.PreparedConnection, state._Landing | None]:
        """Keep ticket URLs native while the bridge can return the blank handoff page."""
        result = attempt.result
        base = address.url.rstrip("/")
        # A fragment of the ticket URL stays with the ticket's redirect.
        fragment = location or ""
        app_url = f"{base}{self.app_path(open_session)}{fragment}"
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
        if ticket_url is None:
            return state.PreparedConnection(result=result, navigation_url=app_url), None
        return state.PreparedConnection(
            result=result, navigation_url=state.SIGN_IN_PAGE, ticket_url=ticket_url
        ), landing


def build_target(host: Any, port: Any) -> DesktopTarget:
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


def _display_port(value: Any) -> int:
    """Return a safe form-prefill port for an invalid target."""

    try:
        return int(value)
    except TypeError, ValueError, OverflowError:
        return 0

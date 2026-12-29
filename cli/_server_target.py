"""CLI target resolution, lifecycle result records, and HTTP health classification."""

from __future__ import annotations

import os
import socket
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from ipaddress import IPv4Address, IPv6Address, ip_address
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit

from core.utils.config import DEFAULT_HOST, Config, resolve_port
from core.utils.logging import resolve_daily_log_path

if TYPE_CHECKING:
    # httpx loads on the first request and psutil on the first local listener
    # check, so commands that never need them (help, parse errors) skip both.
    import httpx
    import psutil  # type: ignore[import-untyped]

DEFAULT_PROBE_TIMEOUT_SECONDS = 0.5


# The kernel completes a local handshake even while the server's Event Loop is
# busy, so connecting to a local target needs only a short budget. A refused
# connection is what takes long: Windows retries the SYN for about 2 s.
LOCAL_CONNECT_TIMEOUT_SECONDS = 0.2


# A busy Event Loop (heavy Run load, a large replay) can hold back a reply for
# seconds. Lifecycle decisions that would treat "no answer" as "not running" give
# a listener this long before concluding it is unresponsive.
PATIENT_PROBE_TIMEOUT_SECONDS = 5.0


HEALTH_PATH = "/health"


#: The server address the CLI connects to when no target option names one.
SERVER_URL_ENVIRONMENT_VARIABLE = "VBOT_SERVER_URL"
_RUN_AGENT_ENVIRONMENT_VARIABLE = "VBOT_RUN_AGENT_ID"
_DEFAULT_PORTS = {"http": 80, "https": 443}


WEBUI_PATH = "/"


# Lifecycle outcomes (`server_management.classify_server`) that `_output` compares
# results with; they live here so loading `_output` does not load the lifecycle stack.
# Another process, not vBot, holds the target port.
NON_VBOT_LISTENER_MESSAGE = "port occupied by non-vBot process"

# A vBot server answers on the target port, but the target data directory's control
# record does not name it: it belongs to another data directory and is left running.
UNRECORDED_SERVER_MESSAGE = "port occupied by a vBot server of another data directory"

# A local listener holds the target port but never answered `/health`, so it is
# neither confirmed as vBot nor known to be foreign.
UNRESPONSIVE_LISTENER_MESSAGE = "port occupied by unresponsive process"

# The control record names a live server process for the target, but the target does
# not answer `/health`: the server is busy, still starting or already stopping.
UNRESPONSIVE_SERVER_MESSAGE = "the server process is running but does not answer its health check"


@dataclass(frozen=True)
class ServerInstance:
    """One resolved server target.

    ``url`` is the origin every request goes to: ``http://<host>:<port>`` for a
    host and port target, or the normalized ``--url`` origin, possibly
    ``https://``. ``data_dir`` is this computer's instance directory, where the
    local access token of a server on this computer is found.
    """

    host: str
    port: int
    data_dir: Path
    url: str
    log_path: Path


@dataclass(frozen=True)
class HealthProbeResult:
    """Result of probing a target server's vBot health endpoint.

    ``reachable`` means some HTTP answer arrived. ``timed_out`` records only that
    none arrived in time: it does not prove a listener exists, because Windows
    reports a refused connection to a closed port as a connect timeout under a
    short budget. ``unresponsive`` is the conclusion of ``probe_health_patiently``:
    a local listener holds the target but never answered.
    """

    reachable: bool
    is_vbot: bool
    status_code: int | None = None
    error: str | None = None
    timed_out: bool = False
    unresponsive: bool = False


@dataclass(frozen=True)
class WebUIProbeResult:
    """Result of probing whether the WebUI is available from the server."""

    available: bool
    status_code: int | None = None
    error: str | None = None


@dataclass(frozen=True)
class RpcFailure:
    """Evidence about one failed RPC, never a rollback claim for a whole command.

    ``data`` is the server error's structured ``data`` object, when it sent one.
    """

    method: str
    request_state: Literal["not_sent", "unknown", "responded"]
    code: str | None = None
    http_status: int | None = None
    data: Mapping[str, Any] | None = field(default=None, compare=False, hash=False)


@dataclass(frozen=True)
class CommandResult:
    """Automation-safe outcome returned by lifecycle commands.

    ``refused`` marks a command the CLI itself refused before any request or change.
    ``recovery_report`` is the report a failed server start wrote (``cli.recovery_report``).
    ``data`` is the command's public JSON result, including confirmed changes on failure.
    """

    ok: bool
    message: str
    instance: ServerInstance
    health: HealthProbeResult | None = None
    webui: WebUIProbeResult | None = None
    log_path: Path | None = None
    process_id: int | None = None
    forced: bool = False
    attention: tuple[str, ...] = ()
    failure: RpcFailure | None = None
    refused: bool = False
    recovery_report: Path | None = None
    data: object | None = field(default=None, hash=False)

    def after_stop(self, stopped: CommandResult) -> CommandResult:
        """A restart reports the new server and whether the old one needed a kill."""
        return replace(self, forced=True) if stopped.forced else self


def resolve_instance(
    *,
    host: str = DEFAULT_HOST,
    port: int | None = None,
    data_dir: str | Path | None = None,
    url: str | None = None,
) -> ServerInstance:
    """Resolve a CLI target using the same port rules as the server.

    ``url`` (a server address such as ``https://vbot.example.com``) replaces
    ``host`` and ``port``; ``data_dir`` still names this computer's instance
    directory. Raises ``ValueError`` for an address :func:`parse_server_url`
    refuses.
    """

    config = Config(data_dir=Path(data_dir) if data_dir is not None else None)
    resolved_data_dir = config.data_dir.expanduser().resolve()
    log_path = resolve_daily_log_path(resolved_data_dir)
    if url is not None:
        address = parse_server_url(url)
        return ServerInstance(
            host=address.host,
            port=address.port,
            data_dir=resolved_data_dir,
            url=address.origin,
            log_path=log_path,
        )
    resolved_port = resolve_port(config, port)
    return ServerInstance(
        host=host,
        port=resolved_port,
        data_dir=resolved_data_dir,
        url=build_server_base_url(host, resolved_port),
        log_path=log_path,
    )


@dataclass(frozen=True)
class ServerAddress:
    """A normalized server address: its origin, host (without brackets) and port.

    ``notes`` name each reading the normalization needed, one ``Note:`` line each.
    """

    origin: str
    host: str
    port: int
    notes: tuple[str, ...] = ()


def parse_server_url(text: str) -> ServerAddress:
    """Normalize a server address to its ``scheme://host[:port]`` origin.

    An address without a scheme is read as ``https://``, or as ``http://`` for a
    loopback host, and a path, query or fragment is dropped: vBot serves at the
    root of its origin. Both readings are reported in ``notes``. Raises
    ``ValueError`` for another scheme, a user name or password, or a missing or
    malformed host or port.
    """

    from core.access.config import is_loopback_host

    raw = text.strip()
    if not raw:
        raise ValueError("The server address is empty; pass one like https://vbot.example.com")
    if any(ord(char) < 33 or ord(char) == 127 for char in raw):
        raise ValueError("The server address contains spaces or control characters")
    notes: list[str] = []
    try:
        inferred_scheme = "://" not in raw
        if inferred_scheme:
            bare_host = urlsplit(f"//{raw}").hostname or ""
            scheme = "http" if is_loopback_host(bare_host) else "https"
            raw = f"{scheme}://{raw}"
        parts = urlsplit(raw)
        explicit_port = parts.port
    except ValueError:
        raise ValueError("The server address has an invalid host or port") from None
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS:
        raise ValueError(
            "The server address must start with https://, or http:// for a "
            "server on this computer or a trusted network"
        )
    host = parts.hostname
    if parts.username is not None or parts.password is not None:
        raise ValueError("Remove the user name and password from the server address")
    if not host:
        raise ValueError("The server address names no host")
    if not host.isascii():
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            raise ValueError("The server address has an invalid host") from None
    if explicit_port == 0:
        raise ValueError("The server address has an invalid host or port")
    port = explicit_port or _DEFAULT_PORTS[scheme]
    origin = f"{scheme}://{f'[{host}]' if ':' in host else host}"
    if port != _DEFAULT_PORTS[scheme]:
        origin += f":{port}"
    if inferred_scheme:
        notes.append(f"Read the server address {origin.split('://', 1)[1]} as {origin}.")
    if parts.path.removeprefix("/") or parts.query or parts.fragment:
        notes.append(
            f"Ignored the path, query or fragment in the server address. Connecting to {origin}."
        )
    return ServerAddress(origin=origin, host=host, port=port, notes=tuple(notes))


def server_origin(url: str) -> str | None:
    """The normalized origin of an absolute ``http(s)`` URL; ``None`` for anything else."""

    if "://" not in url:
        return None
    try:
        return parse_server_url(url).origin
    except ValueError:
        return None


def selected_server_url(arguments: object) -> str | None:
    """The server address a command targets: ``--url``, else ``VBOT_SERVER_URL``.

    An explicit ``--host`` or ``--port`` overrides the environment variable, and
    so does an Agent's Run (``VBOT_RUN_AGENT_ID``): its commands reach the server
    that runs it, which the instance variables of its shell name.
    """

    url = getattr(arguments, "url", None)
    if url:
        return str(url)
    explicit = getattr(arguments, "_target_arguments", {})
    if "host" in explicit or "port" in explicit:
        return None
    if os.environ.get(_RUN_AGENT_ENVIRONMENT_VARIABLE, "").strip():
        return None
    return os.environ.get(SERVER_URL_ENVIRONMENT_VARIABLE, "").strip() or None


def is_loopback_target(instance: ServerInstance) -> bool:
    """Whether requests to ``instance`` go to this computer's loopback interface."""

    from core.access.config import is_loopback_host

    host = urlsplit(instance.url).hostname
    return host is not None and is_loopback_host(host)


def is_url_target(instance: ServerInstance) -> bool:
    """Whether only ``--url`` names ``instance``: ``--host`` and ``--port`` reach only ``http``."""

    url = urlsplit(instance.url)
    return url.scheme != "http" or url.port != instance.port


def _connect_host(host: str) -> str:
    """Translate a bind host to the address both HTTP and listener lookup target."""

    host = host.removeprefix("[").removesuffix("]")
    if host in WILDCARD_HOSTS:
        return "::1" if host == "::" else "127.0.0.1"
    return host


def build_server_base_url(host: str, port: int) -> str:
    """Build the direct, IPv6-safe HTTP base URL for one server target."""

    connect_host = _connect_host(host)
    if ":" in connect_host:
        connect_host = f"[{connect_host}]"
    return f"http://{connect_host}:{port}"


def probe_health(
    instance: ServerInstance,
    *,
    timeout_seconds: float = DEFAULT_PROBE_TIMEOUT_SECONDS,
) -> HealthProbeResult:
    """Probe `/health` and classify only the exact vBot health response as vBot.

    Always ask the target: a host socket table can omit a listener in another
    network namespace. A local request gets ``LOCAL_CONNECT_TIMEOUT_SECONDS``
    to connect, bounding the delay of a refused connection on Windows.
    """

    import httpx

    from core.utils.tls import ssl_context_for

    local = is_local_target(instance)
    timeout: httpx.Timeout | float = timeout_seconds
    if local:
        connect = min(timeout_seconds, LOCAL_CONNECT_TIMEOUT_SECONDS)
        timeout = httpx.Timeout(timeout_seconds, connect=connect)
    url = _probe_url(instance, HEALTH_PATH)
    try:
        response = httpx.get(
            url,
            timeout=timeout,
            trust_env=False,
            verify=ssl_context_for(url),
        )
    except httpx.RequestError as exc:
        return HealthProbeResult(
            reachable=False,
            is_vbot=False,
            error=exc.__class__.__name__,
            timed_out=isinstance(exc, httpx.TimeoutException),
        )
    return health_result(response)


def probe_startup_health(instance: ServerInstance, *, patient: bool = False) -> HealthProbeResult:
    """Skip Windows' refused-connect wait only for a verifiably closed loopback port."""
    if sys.platform == "win32" and is_loopback_target(instance):
        import psutil  # type: ignore[import-untyped]

        # Match any address on the port. A dual-stack listener or forwarded
        # connection still gets an HTTP probe, as does an unreadable table.
        try:
            listeners = psutil.net_connections(kind="tcp")
        except OSError, psutil.Error:
            pass
        else:
            if not any(
                row.status == psutil.CONN_LISTEN and row.laddr.port == instance.port
                for row in listeners
            ):
                return HealthProbeResult(reachable=False, is_vbot=False, error="ConnectError")
    return probe_health_patiently(instance) if patient else probe_health(instance)


def probe_health_patiently(instance: ServerInstance) -> HealthProbeResult:
    """Probe `/health`, telling a missing server from a listener that is only busy.

    The quick probe suits polling loops, but a lifecycle decision made on one
    missed answer would take a stalled Event Loop for a server that is not
    running. When the quick probe times out and a local listener holds the target,
    one longer probe follows; a listener that still does not answer is reported
    ``unresponsive``. Without a local listener, or for a remote target, the quick
    result stands.
    """

    health = probe_health(instance)
    if not health.timed_out or not has_local_listener(instance):
        return health
    health = probe_health(instance, timeout_seconds=PATIENT_PROBE_TIMEOUT_SECONDS)
    if health.timed_out:
        return replace(health, unresponsive=True)
    return health


def health_result(response: httpx.Response) -> HealthProbeResult:
    """Classify one `/health` response; only the exact vBot body counts as vBot."""

    import httpx

    if response.status_code != httpx.codes.OK:
        return HealthProbeResult(reachable=True, is_vbot=False, status_code=response.status_code)

    try:
        payload = response.json()
    except ValueError:
        return HealthProbeResult(reachable=True, is_vbot=False, status_code=response.status_code)

    return HealthProbeResult(
        reachable=True,
        is_vbot=payload == {"status": "ok"},
        status_code=response.status_code,
    )


def probe_webui(
    instance: ServerInstance,
    *,
    timeout_seconds: float = DEFAULT_PROBE_TIMEOUT_SECONDS,
) -> WebUIProbeResult:
    """Probe `/` separately from API health to classify WebUI availability."""

    import httpx

    from core.utils.tls import ssl_context_for

    url = _probe_url(instance, WEBUI_PATH)
    try:
        response = httpx.get(
            url,
            timeout=timeout_seconds,
            trust_env=False,
            verify=ssl_context_for(url),
        )
    except httpx.RequestError as exc:
        return WebUIProbeResult(available=False, error=exc.__class__.__name__)

    return WebUIProbeResult(
        available=200 <= response.status_code < 400,
        status_code=response.status_code,
    )


def _probe_url(instance: ServerInstance, path: str) -> str:
    """Return the probe URL for health and WebUI checks; a wildcard host is probed on loopback."""

    if is_url_target(instance):
        return f"{instance.url}{path}"
    return f"{build_server_base_url(instance.host, instance.port)}{path}"


WILDCARD_HOSTS = {"", "*", "0.0.0.0", "::"}


def find_listening_process(instance: ServerInstance) -> psutil.Process | None:
    """Find the local process listening on the resolved TCP host and port."""

    import psutil  # type: ignore[import-untyped]

    addresses = _local_target_addresses(instance)
    if not addresses:
        return None
    for process in psutil.process_iter():
        try:
            connections = process.net_connections(kind="tcp")
        except psutil.Error:
            continue
        for connection in connections:
            if connection.status != psutil.CONN_LISTEN:
                continue
            if _connection_matches_instance(connection, instance.port, addresses):
                return process
    return None


def has_local_listener(instance: ServerInstance) -> bool:
    """Return whether a local socket listens on the resolved TCP host and port.

    One system-wide table read, unlike ``find_listening_process``, which needs a
    per-process scan to name the owner. An unreadable table counts as no listener,
    so a lifecycle decision falls back to the quick probe's verdict.
    """

    import psutil  # type: ignore[import-untyped]

    addresses = _local_target_addresses(instance)
    if not addresses:
        return False
    try:
        connections = psutil.net_connections(kind="tcp")
    except psutil.Error, OSError:
        return False
    return any(
        connection.status == psutil.CONN_LISTEN
        and _connection_matches_instance(connection, instance.port, addresses)
        for connection in connections
    )


def is_local_target(instance: ServerInstance) -> bool:
    """Require local addresses before treating a target as a local process owner."""

    return bool(_local_target_addresses(instance))


def _local_target_addresses(instance: ServerInstance) -> set[IPv4Address | IPv6Address]:
    """Resolve once so listener matching uses the addresses checked for locality.

    A wildcard socket only covers this machine, not every same-family address.
    Reject mixed local/remote DNS answers too: the health request could reach
    any returned address, so it cannot identify a local process reliably.
    """

    host = _connect_host(instance.host)
    try:
        addresses = {ip_address(host)}
    except ValueError:
        try:
            infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
            addresses = {ip_address(info[4][0]) for info in infos}
        except socket.gaierror, ValueError:
            return set()
    if all(address.is_loopback for address in addresses):
        return addresses
    import psutil  # type: ignore[import-untyped]

    try:
        interfaces = psutil.net_if_addrs()
    except psutil.Error, OSError:
        return set()
    local_addresses = set()
    for entries in interfaces.values():
        for entry in entries:
            if entry.family not in {socket.AF_INET, socket.AF_INET6}:
                continue
            try:
                interface = ip_address(entry.address)
            except ValueError:
                continue
            local_addresses.add(interface)
            if isinstance(interface, IPv6Address) and interface.scope_id is not None:
                local_addresses.add(IPv6Address(interface.packed))
    if not all(address.is_loopback or address in local_addresses for address in addresses):
        return set()
    # Interface listings include the IPv6 zone, but a socket listing can
    # omit it. Accept the bare address only after verifying the named zone.
    return addresses | {ip_address(address.packed) for address in addresses}


def _connection_matches_instance(
    connection: object, port: int, addresses: set[IPv4Address | IPv6Address]
) -> bool:
    """Return whether a listening socket can receive the probed target traffic."""

    local_address = getattr(connection, "laddr", None)
    if local_address is None or getattr(local_address, "port", None) != port:
        return False

    local_ip = _connection_local_ip(local_address)
    if local_ip in {"", "*"}:
        return True
    try:
        listener = ip_address(local_ip)
    except ValueError:
        return False
    if listener.is_unspecified:
        return any(address.version == listener.version for address in addresses)
    return listener in addresses


def _connection_local_ip(local_address: object) -> str:
    """Extract the local IP from psutil address tuple or namedtuple values."""

    ip = getattr(local_address, "ip", None)
    if ip is not None:
        return str(ip)
    try:
        return str(local_address[0])  # type: ignore[index]
    except IndexError, TypeError:
        return ""

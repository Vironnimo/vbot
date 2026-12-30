"""Explicit per-user payload installation, separate from Runtime data initialization."""

from __future__ import annotations

import argparse
import base64
import json
import stat
from pathlib import Path

from cli.application._data_removal import forget_finished_uninstall
from cli.application._install_recovery import FirstInstall
from cli.application.packages import validate_release
from cli.application.state import (
    CHANNEL_URLS,
    SHAPES,
    ApplicationError,
    Installation,
    current_platform,
    exclusive,
)
from core.access.config import (
    ACCESS_MODES,
    AccessConfig,
    AccessConfigError,
    access_config,
    check_bind_host,
    default_host,
    load_tls_context,
)
from core.utils.config import DEFAULT_PORT
from core.utils.file_status import is_dir_strict, is_link_status, stat_or_none

#: Global Agent defaults a new data directory starts with. An install-time seed,
#: not a Runtime fallback: an existing data directory keeps its settings.
FRESH_AGENT_DEFAULTS = {"thinking_effort": "high"}


def install_payload(
    root: Path,
    payload: Path,
    *,
    shape: str,
    host: str | None = None,
    port: int = DEFAULT_PORT,
    data_dir: Path | None = None,
    public_key: str = "",
    channel: str = "release",
    access: AccessConfig | None = None,
    defer_completion: bool = False,
    finish: bool = False,
) -> Installation:
    """Install ``payload`` at ``root``.

    A server installation records its access configuration (default ``local``);
    ``host`` defaults to the mode's bind address.
    """
    root = root.expanduser()
    root_status = stat_or_none(root, follow_symlinks=False)
    if root_status is not None and is_link_status(root_status):
        raise ApplicationError("Application root must not be a link or junction")
    root, payload = root.resolve(), payload.expanduser().resolve()
    resolved_root = root
    if (
        resolved_root == resolved_root.parent
        or resolved_root == Path.home().resolve()
        or resolved_root.is_relative_to(payload)
        or payload.is_relative_to(resolved_root)
    ):
        raise ApplicationError(
            "Choose a dedicated application directory outside the supplied payload"
        )
    if (
        shape not in SHAPES
        or type(port) is not int
        or not 1 <= port <= 65535
        or channel not in CHANNEL_URLS
    ):
        raise ApplicationError("Invalid application installation options")
    server_access, server_host = _server_access(shape, access, host)
    manifest = validate_release(
        payload, shape=shape, platform=current_platform(), access=server_access
    )
    if public_key:
        try:
            if len(base64.b64decode(public_key, validate=True)) != 32:
                raise ValueError
        except ValueError as exc:
            raise ApplicationError(
                "Release public key must be base64 raw Ed25519 public key"
            ) from exc
    resolved_data = (data_dir or Path.home() / ".vbot").expanduser().resolve()
    if shape != "desktop-client":
        if resolved_data.is_relative_to(root) or root.is_relative_to(resolved_data):
            raise ApplicationError("Application and server data directories must be separate")
        if resolved_data.is_relative_to(payload):
            raise ApplicationError(
                "Choose a server data directory outside the installation payload"
            )
        # A missing path below a file cannot be initialized either.
        for path in (resolved_data, *resolved_data.parents):
            if (status := stat_or_none(path)) is not None:
                if not stat.S_ISDIR(status.st_mode):
                    raise ApplicationError(f"The server data path is blocked by a file at {path}")
                break
    install = Installation(
        root,
        shape,
        server_host,
        None if shape == "desktop-client" else port,
        None if shape == "desktop-client" else str(resolved_data),
        release_url=CHANNEL_URLS[channel],
        release_public_key=public_key,
        server_access=server_access,
    )
    transaction = FirstInstall(install, payload, manifest, deferred=defer_completion or finish)
    # Refuse a foreign root before creating a lock file inside it.
    transaction.inspect()
    with exclusive(root):
        # Another installer can finish after inspection and before this lock.
        pending, active = transaction.inspect(verify_partial=True)
        if finish and not (pending and active):
            raise ApplicationError("First installation must activate its package before completion")
        if active:
            transaction.verify_destination()
        else:
            if not pending:
                transaction.reserve()
            forget_finished_uninstall(root)
            transaction.publish_payload()
        # A resumed installation can already be active but missing a launcher.
        transaction.publish_bootstraps()
        if not active:
            if install.owns_server and not is_dir_strict(resolved_data):
                _initialize_data(resolved_data)
            transaction.publish_controls()
        if not defer_completion:
            transaction.finish()
    return install


def _server_access(
    shape: str, access: AccessConfig | None, host: str | None
) -> tuple[AccessConfig | None, str | None]:
    """The access configuration and bind host a new installation records."""
    if shape == "desktop-client":
        if access is not None:
            raise ApplicationError("A Desktop Client has no server whose access could be set")
        return None, None
    selected = access or access_config("local")
    bind = host or default_host(selected)
    try:
        check_bind_host(selected, bind)
        if selected.direct_tls:
            assert selected.tls_cert is not None and selected.tls_key is not None
            load_tls_context(selected.tls_cert, selected.tls_key)
    except AccessConfigError as exc:
        raise ApplicationError(str(exc)) from exc
    return selected, bind


def add_access_arguments(parser: argparse.ArgumentParser) -> None:
    """The access options installers and ``vbot application access set`` share."""
    parser.add_argument(
        "--allow-network",
        action="append",
        default=[],
        metavar="<cidr>",
        help="lan: also admit this network, for example a VPN's 100.64.0.0/10 (repeatable)",
    )
    parser.add_argument(
        "--allow-host",
        action="append",
        default=[],
        metavar="<name>",
        help="also accept this name in a request's Host header, such as a DNS name of this "
        "machine (repeatable)",
    )
    parser.add_argument(
        "--public-url",
        metavar="<https-url>",
        help="authenticated: the HTTPS address browsers use, such as https://vbot.example.org",
    )
    parser.add_argument(
        "--trusted-proxy",
        action="append",
        default=[],
        metavar="<ip-or-cidr>",
        help="authenticated: the reverse proxy that terminates HTTPS (repeatable)",
    )
    parser.add_argument(
        "--tls-cert", metavar="<path>", help="authenticated: certificate chain file for HTTPS"
    )
    parser.add_argument("--tls-key", metavar="<path>", help="authenticated: private key file")


def access_from_arguments(mode: str, args: argparse.Namespace) -> AccessConfig:
    """Validate the access options of ``add_access_arguments``."""
    try:
        return access_config(
            mode,
            allow_networks=args.allow_network,
            allow_hosts=args.allow_host,
            public_url=args.public_url,
            trusted_proxies=args.trusted_proxy,
            tls_cert=args.tls_cert,
            tls_key=args.tls_key,
        )
    except AccessConfigError as exc:
        raise ApplicationError(str(exc)) from exc


def _initialize_data(data_dir: Path) -> None:
    from core.storage.layout import INITIAL_SETTINGS_DOCUMENT, initialize_data_directory

    settings = json.loads(INITIAL_SETTINGS_DOCUMENT)
    settings["defaults"] = {"agent": dict(FRESH_AGENT_DEFAULTS)}
    # A directory that appeared after the existence check belongs to its creator.
    try:
        initialize_data_directory(
            data_dir, require_new=True, new_root_settings=json.dumps(settings, indent=2) + "\n"
        )
    except FileExistsError:
        if not is_dir_strict(data_dir):
            raise


def main(argv: list[str] | None = None) -> int:
    """The only installation command line.

    Windows bootstraps route ``vBot.exe application install ...`` here, running the
    payload's own runtime; ``install.sh`` runs this module with that runtime directly.
    """
    parser = argparse.ArgumentParser(description="Install a prepared vBot payload")
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--payload", type=Path, required=True)
    parser.add_argument("--shape", choices=sorted(SHAPES), required=True)
    parser.add_argument("--host", help="Bind address; default 127.0.0.1, or 0.0.0.0 for lan")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--public-key", default="")
    parser.add_argument("--channel", choices=sorted(CHANNEL_URLS), default="release")
    parser.add_argument("--access", choices=ACCESS_MODES, help="Server access mode (default local)")
    phases = parser.add_mutually_exclusive_group()
    phases.add_argument("--defer-completion", action="store_true", help=argparse.SUPPRESS)
    phases.add_argument("--finish", action="store_true", help=argparse.SUPPRESS)
    add_access_arguments(parser)
    args = parser.parse_args(argv)
    given = args.access is not None or any(
        (
            args.allow_network,
            args.allow_host,
            args.public_url,
            args.trusted_proxy,
            args.tls_cert,
            args.tls_key,
        )
    )
    install_payload(
        args.root,
        args.payload,
        shape=args.shape,
        host=args.host,
        port=args.port,
        data_dir=args.data_dir,
        public_key=args.public_key,
        channel=args.channel,
        access=access_from_arguments(args.access or "local", args) if given else None,
        defer_completion=args.defer_completion,
        finish=args.finish,
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ApplicationError, OSError) as error:
        raise SystemExit(str(error)) from None

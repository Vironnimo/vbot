"""Opt-in, self-signed HTTPS for an installation or a development server."""

from __future__ import annotations

import argparse
import ipaddress
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from cli.application.install import access_from_arguments
from cli.application.state import ApplicationError, contained
from core.access.config import AccessConfig, access_config, load_tls_context
from core.utils.atomic import atomic_write_bytes
from core.utils.owner_only import read_owner_only_text


def _identity(config: AccessConfig) -> x509.GeneralName:
    origin = config.public_origin()
    assert origin is not None
    host = origin[1]
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return x509.DNSName(host.removesuffix("."))
    if address.is_unspecified or "%" in host:
        raise ApplicationError("--public-url needs a reachable address or host name")
    return x509.IPAddress(address)


def _issue(directory: Path, identity: x509.GeneralName) -> None:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "vBot")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=5 * 365))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.SubjectAlternativeName([identity]), critical=False)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(key, hashes.SHA256())
    )
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    atomic_write_bytes(
        directory / "cert.pem",
        cert.public_bytes(serialization.Encoding.PEM),
        owner_only=True,
        replace_existing=False,
    )
    atomic_write_bytes(
        directory / "key.pem",
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
        owner_only=True,
        replace_existing=False,
    )


def _reusable(root: Path, current: AccessConfig, identity: x509.GeneralName) -> bool:
    # A retry after a failed Autostart refresh must preserve the phone's certificate pin.
    if not current.tls_cert or not current.tls_key:
        return False
    directory = Path(current.tls_cert).parent
    if (
        directory.parent != root / "tls"
        or not re.fullmatch(r"[a-f0-9]{32}", directory.name)
        or Path(current.tls_cert) != directory / "cert.pem"
        or Path(current.tls_key) != directory / "key.pem"
    ):
        return False
    cert = contained(root, f"tls/{directory.name}/cert.pem")
    key = contained(root, f"tls/{directory.name}/key.pem")
    try:
        leaf = x509.load_pem_x509_certificate(read_owner_only_text(cert).encode())
        names = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        if list(names) != [identity] or not (
            leaf.not_valid_before_utc <= datetime.now(UTC) < leaf.not_valid_after_utc
        ):
            return False
        private_key = serialization.load_pem_private_key(
            read_owner_only_text(key).encode(), password=None
        )
        return private_key.public_key() == leaf.public_key()
    except FileNotFoundError, ValueError, TypeError, UnsupportedAlgorithm, x509.ExtensionNotFound:
        return False


def generated_access(root: Path, current: AccessConfig, args: argparse.Namespace) -> AccessConfig:
    """Validate all access arguments before creating anything under the installation lock."""
    if args.mode != "authenticated":
        raise ApplicationError("--generate-certificate requires authenticated access")
    if args.tls_cert is not None or args.tls_key is not None or args.trusted_proxy:
        raise ApplicationError(
            "Use --generate-certificate without --tls-cert, --tls-key or --trusted-proxy"
        )
    directory = contained(root, f"tls/{uuid4().hex}")
    options = argparse.Namespace(**vars(args))
    options.tls_cert = directory / "cert.pem"
    options.tls_key = directory / "key.pem"
    selected = access_from_arguments(args.mode, options)
    identity = _identity(selected)
    if _reusable(root, current, identity):
        return replace(selected, tls_cert=current.tls_cert, tls_key=current.tls_key)
    _issue(directory, identity)
    return selected


def main(argv: list[str] | None = None) -> None:
    """Issue a pair for an unpackaged development server, without configuring a server."""
    parser = argparse.ArgumentParser(description="Create a self-signed vBot HTTPS certificate")
    parser.add_argument("public_url", help="The server's HTTPS origin, including its port")
    parser.add_argument("directory", type=Path, help="New directory for cert.pem and key.pem")
    args = parser.parse_args(argv)
    directory = args.directory.expanduser().absolute()
    try:
        config = access_config(
            "authenticated",
            public_url=args.public_url,
            tls_cert=directory / "cert.pem",
            tls_key=directory / "key.pem",
        )
        _issue(directory, _identity(config))
        assert config.tls_cert and config.tls_key
        load_tls_context(config.tls_cert, config.tls_key)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(f'--tls-cert "{config.tls_cert}" --tls-key "{config.tls_key}"')


if __name__ == "__main__":
    main()

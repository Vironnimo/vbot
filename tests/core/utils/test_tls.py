"""Tests for the process-wide outbound TLS context."""

from __future__ import annotations

import ast
import ssl
import threading
from pathlib import Path

import httpx
import pytest

from core.utils import tls

_REPO_ROOT = Path(__file__).parents[3]
_HTTPX_CONSTRUCTORS = frozenset({"AsyncClient", "Client", "AsyncHTTPTransport", "HTTPTransport"})
# Everything that runs inside the server process, bundled Extensions included.
_SERVER_SOURCE_ROOTS = ("core", "server", "resources/extensions")


def _reset_shared_context(monkeypatch: pytest.MonkeyPatch) -> None:
    # Wait out any prewarm thread a bootstrapped Runtime left building in this process.
    tls.shared_ssl_context()
    tls.shared_ssl_context(http2=True)
    monkeypatch.setattr(tls, "_contexts", {})


def test_shared_context_is_one_verifying_context() -> None:
    context = tls.shared_ssl_context()
    http2_context = tls.shared_ssl_context(http2=True)

    assert tls.shared_ssl_context() is context
    assert tls.shared_ssl_context(http2=True) is http2_context
    assert http2_context is not context
    assert tls.ssl_context_for("https://api.example.com/v1") is context
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True
    # The operating system's trusted CAs count as well as the certifi bundle.
    system = ssl.create_default_context()
    trusted = context.get_ca_certs(binary_form=True)
    assert all(ca in trusted for ca in system.get_ca_certs(binary_form=True))
    assert http2_context.verify_mode == ssl.CERT_REQUIRED
    assert http2_context.check_hostname is True
    assert http2_context.get_ca_certs(binary_form=True) == trusted


@pytest.mark.parametrize("url", ["http://127.0.0.1:8420/api/rpc", "HTTP://[::1]:8420/health"])
def test_plain_http_urls_get_a_fail_closed_context_without_ca_parsing(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    def no_bundle(*_args: object, **_kwargs: object) -> ssl.SSLContext:
        raise AssertionError("a plain-http client must not parse the CA bundle")

    _reset_shared_context(monkeypatch)
    monkeypatch.setattr(httpx, "create_ssl_context", no_bundle)

    context = tls.ssl_context_for(url)

    assert tls.ssl_context_for(url) is context
    # Verification stays on: a TLS handshake through this context cannot succeed.
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True
    assert context.get_ca_certs() == []


def test_concurrent_first_use_builds_the_context_once(monkeypatch: pytest.MonkeyPatch) -> None:
    _reset_shared_context(monkeypatch)
    release = threading.Event()
    builds: list[ssl.SSLContext] = []

    def slow_build() -> ssl.SSLContext:
        release.wait(timeout=5)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        builds.append(context)
        return context

    monkeypatch.setattr(httpx, "create_ssl_context", slow_build)
    results: list[ssl.SSLContext] = []
    threads = [
        threading.Thread(target=lambda: results.append(tls.shared_ssl_context())) for _ in range(8)
    ]
    for thread in threads:
        thread.start()
    release.set()
    for thread in threads:
        thread.join(timeout=5)

    assert len(builds) == 1
    assert results == [builds[0]] * 8


def test_prewarm_builds_and_imports_off_the_calling_thread_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _reset_shared_context(monkeypatch)
    build_threads: list[str] = []
    imports: list[tuple[str, str]] = []
    done = threading.Event()

    def build() -> ssl.SSLContext:
        build_threads.append(threading.current_thread().name)
        return ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)

    def import_module(name: str) -> None:
        imports.append((threading.current_thread().name, name))
        if len(imports) == len(tls._LAZY_TRANSPORT_MODULES):  # noqa: SLF001 - the prewarm list.
            done.set()

    monkeypatch.setattr(httpx, "create_ssl_context", build)
    monkeypatch.setattr(tls.importlib, "import_module", import_module)

    tls.prewarm_outbound_http()
    assert done.wait(timeout=5)
    context = tls.shared_ssl_context()

    assert build_threads == ["vbot-http-prewarm", "vbot-http-prewarm"]
    assert imports == [
        ("vbot-http-prewarm", "httpcore"),
        ("vbot-http-prewarm", "anyio._backends._asyncio"),
        ("vbot-http-prewarm", "h2.connection"),
    ]
    assert tls.shared_ssl_context() is context


def _missing_httpx_context(call: ast.Call, *, cli: bool) -> bool:
    """A bare httpx client re-parses the CA bundle, blocking the Event Loop per client.

    ``httpx2`` (the MCP SDK's client) would instead verify through the system trust
    store, unlike every other outbound client. A client skips ``verify`` only for a
    transport it builds in the call itself: any other ``transport=`` value may be
    ``None`` at runtime, and the client then builds its default transport from
    ``verify``.
    """
    if not isinstance(call.func, ast.Attribute) or call.func.attr not in _HTTPX_CONSTRUCTORS:
        return False
    target = call.func.value
    if not (isinstance(target, ast.Name) and target.id in {"httpx", "httpx2"}):
        return False
    keywords = {keyword.arg: keyword.value for keyword in call.keywords}
    if "verify" in keywords or isinstance(keywords.get("transport"), ast.Call):
        return False
    # The shared CLI target options supply verify.
    return not (
        cli
        and any(
            keyword.arg is None
            and isinstance(keyword.value, ast.Call)
            and isinstance(keyword.value.func, ast.Name)
            and keyword.value.func.id == "http_options"
            for keyword in call.keywords
        )
    )


def _websocket_connect_names(tree: ast.Module) -> set[str]:
    return {
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "websockets.asyncio.client"
        for alias in node.names
        if alias.name == "connect"
    }


def test_outbound_clients_pass_explicit_tls_contexts() -> None:
    """Guard httpx and server WebSocket calls in one pass over application sources."""
    missing: list[str] = []
    for package in (*_SERVER_SOURCE_ROOTS, "cli"):
        for path in (_REPO_ROOT / package).rglob("*.py"):
            source = path.read_text(encoding="utf-8")
            http = "httpx" in source and any(name in source for name in _HTTPX_CONSTRUCTORS)
            websocket = package != "cli" and "websockets.asyncio.client" in source
            if not http and not websocket:
                continue
            relative = path.relative_to(_REPO_ROOT).as_posix()
            tree = ast.parse(source, filename=relative)
            connect_names = _websocket_connect_names(tree) if websocket else set()
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                if http and _missing_httpx_context(node, cli=package == "cli"):
                    missing.append(f"{relative}:{node.lineno} missing verify")
                if (
                    isinstance(node.func, ast.Name)
                    and node.func.id in connect_names
                    and not any(keyword.arg == "ssl" for keyword in node.keywords)
                ):
                    missing.append(f"{relative}:{node.lineno} missing ssl")

    assert missing == []

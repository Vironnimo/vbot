"""Shared fakes for CLI command tests: a server target and a scripted RPC endpoint."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any

import httpx

from cli.server_management import ServerInstance, build_server_base_url
from cli.sign_ins import PendingPairing, SignIn, SignInStore
from core.access.local_token import create_local_access_token, publish_local_access_token
from core.utils.logging import resolve_daily_log_path

# Runs one ``vbot`` command line against the test target: (exit code, stdout, stderr).
RunCli = Callable[..., tuple[int, str, str]]


def child_parsers(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    return next(
        (a.choices for a in parser._actions if isinstance(a, argparse._SubParsersAction)), {}
    )


def command_parsers(root: argparse.ArgumentParser) -> Iterator[argparse.ArgumentParser]:
    """Visit each command once, including leaves reached by both legacy and nested paths."""
    seen = set()
    pending = [root]
    while pending:
        parser = pending.pop()
        if parser not in seen:
            seen.add(parser)
            yield parser
            pending.extend(child_parsers(parser).values())


def make_instance(tmp_path: Path, *, host: str = "127.0.0.1", port: int = 8420) -> ServerInstance:
    data_dir = tmp_path / "data"
    return ServerInstance(
        host=host,
        port=port,
        data_dir=data_dir,
        url=build_server_base_url(host, port),
        log_path=resolve_daily_log_path(data_dir),
    )


def start_local_token(
    data_dir: Path, port: int, *, listening: Iterable[str] = ("127.0.0.1",)
) -> str:
    """Publish a fresh local access token the way a server listening there does."""
    token = create_local_access_token(data_dir, port)
    publish_local_access_token(token, listening)
    return token.value


def seed_sign_in(sign_in: SignIn) -> None:
    """Complete a pairing in the isolated CLI sign-in store."""
    store = SignInStore()
    pairing = PendingPairing(
        sign_in.origin, "pr_test", "test-secret", "K7QM-4XPA", sign_in.device_name, 1.8e9, 2.0
    )
    store.save_pending(pairing)
    assert store.save_sign_in(sign_in, pairing=pairing)


class FakeRpc:
    """Answers the CLI's RPC posts from scripted replies and records every call.

    Each method answers with its queued replies in order; the last reply repeats. A call to a
    method without a reply fails the test, so every RPC a command sends is accounted for.
    An attachment upload is recorded and answered as the method ``upload``, its params
    the uploaded ``filename`` and ``data``.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.timeouts: list[Any] = []
        self._replies: dict[str, list[httpx.Response]] = {}

    def reply(self, method: str, result: dict[str, Any] | None = None) -> FakeRpc:
        response = httpx.Response(200, json={"ok": True, "result": result or {}})
        self._replies.setdefault(method, []).append(response)
        return self

    def fail(
        self,
        method: str,
        code: str,
        message: str,
        *,
        status: int = 400,
        data: dict[str, Any] | None = None,
    ) -> FakeRpc:
        error: dict[str, Any] = {"code": code, "message": message}
        if data is not None:
            error["data"] = data
        response = httpx.Response(status, json={"ok": False, "error": error})
        self._replies.setdefault(method, []).append(response)
        return self

    def respond(self, method: str, body: Any, *, status: int = 200) -> FakeRpc:
        """Queue a raw response body, for malformed or transport-level replies."""
        self._replies.setdefault(method, []).append(httpx.Response(status, json=body))
        return self

    def post(
        self,
        url: str,
        *,
        timeout: Any,
        trust_env: bool,
        verify: Any,
        auth: httpx.Auth,
        json: dict[str, Any] | None = None,
        files: dict[str, tuple[str, bytes]] | None = None,
    ) -> httpx.Response:
        assert trust_env is False, "CLI RPC must ignore ambient proxy settings"
        if files is not None:
            assert url.endswith("/api/upload"), url
            filename, data = files["file"]
            method, params = "upload", {"filename": filename, "data": data}
        else:
            assert json is not None
            method, params = json["method"], json["params"]
        self.calls.append((method, params))
        self.timeouts.append(timeout)
        replies = self._replies.get(method)
        if not replies:
            raise AssertionError(f"unexpected RPC {method} {params}")
        return replies.pop(0) if len(replies) > 1 else replies[0]

    @property
    def methods(self) -> list[str]:
        return [method for method, _params in self.calls]

    def params(self, method: str) -> dict[str, Any]:
        """Return the params of the only call to ``method``."""
        matching = [params for called, params in self.calls if called == method]
        assert len(matching) == 1, (method, self.calls)
        return matching[0]

"""Contract of Claude Code's prompt-free authentication status probe."""

from __future__ import annotations

import json
import subprocess
from typing import Any

import pytest

from core.providers._claude_agent_auth import read_cli_version, read_login_status


@pytest.mark.parametrize(
    ("exit_code", "logged_in", "latest", "expected_status", "expected_expiry"),
    [
        (0, True, "3000-01-02T03:04:05.000Z", "logged_in", "3000-01-02T03:04:05.000000Z"),
        (0, True, "2000-01-02T03:04:05.000Z", "expired", "2000-01-02T03:04:05.000000Z"),
        (0, True, "invalid", "logged_in", None),
        (1, False, None, "logged_out", None),
        (2, False, None, "check_failed", None),
    ],
)
def test_uses_public_auth_status_without_returning_account_details(
    monkeypatch: pytest.MonkeyPatch,
    exit_code: int,
    logged_in: bool,
    latest: str | None,
    expected_status: str,
    expected_expiry: str | None,
) -> None:
    def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        assert args[0] == "fake-claude"
        assert args[-3:] == ["auth", "status", "--json"]
        assert kwargs["stdin"] == subprocess.DEVNULL
        assert kwargs["stderr"] == subprocess.DEVNULL
        payload = {
            "loggedIn": logged_in,
            "loginExpiresAt": latest,
            "email": "private",
            "configDirectory": "private",
        }
        return subprocess.CompletedProcess(args, exit_code, json.dumps(payload).encode())

    monkeypatch.setattr(subprocess, "run", run)
    status = read_login_status("fake-claude")
    assert status["status"] == expected_status
    assert status.get("login_expires_at") == expected_expiry
    assert "private" not in repr(status)


@pytest.mark.parametrize(
    ("account", "expected"),
    [
        ({"authMethod": "claude.ai", "subscriptionType": "pro"}, True),
        ({"authMethod": "claude.ai"}, None),
        ({"authMethod": "claude.ai", "subscriptionType": None}, None),
        ({"authMethod": "oauth_token"}, None),
        ({"authMethod": "oauth_token", "subscriptionType": " "}, None),
        ({"authMethod": "oauth_token", "subscriptionType": "max"}, True),
        ({"authMethod": "api_key"}, False),
        ({"authMethod": "unexpected"}, None),
    ],
)
def test_auth_status_reports_subscription_source_only_when_known(
    monkeypatch: pytest.MonkeyPatch,
    account: dict[str, Any],
    expected: bool | None,
) -> None:
    def run(args: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        payload = {
            "loggedIn": True,
            "apiProvider": "firstParty",
            **account,
        }
        return subprocess.CompletedProcess(args, 0, json.dumps(payload).encode())

    monkeypatch.setattr(subprocess, "run", run)
    assert read_login_status("fake-claude")["subscription_source"] is expected


def test_version_fallback_keeps_only_the_version(monkeypatch: pytest.MonkeyPatch) -> None:
    def run(args: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        assert args == ["fake-claude", "--version"]
        return subprocess.CompletedProcess(args, 0, b"2.1.248 (Claude Code)\n")

    monkeypatch.setattr(subprocess, "run", run)
    assert read_cli_version("fake-claude") == "2.1.248"

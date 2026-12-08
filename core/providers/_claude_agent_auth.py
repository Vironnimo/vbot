"""Read Claude Code's public CLI auth status without querying a Model."""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from datetime import UTC, datetime
from typing import Any

from core.utils.process_flags import subprocess_creation_flags
from core.utils.timestamps import format_canonical_timestamp, parse_timestamp
from core.utils.workers import BoundedWorkerPool

AUTH_STATUS_POOL = BoundedWorkerPool(name="claude-code-auth", max_workers=1)
AUTH_CHECK_FAILED_MESSAGE = "Claude Code did not report its sign-in status."


def login_command(path: str | None) -> str:
    if not path:
        return "claude auth login"
    if os.name == "nt":
        # PowerShell also recognizes typographic single quotes as delimiters.
        quoted_path = "".join(char * 2 if char in "'‘’‚‛" else char for char in path)
        return f"& '{quoted_path}' auth login"
    return shlex.join((path, "auth", "login"))


def _read_cli(path: str, *args: str) -> subprocess.CompletedProcess[bytes] | None:
    try:
        return subprocess.run(
            [path, *args],
            env={**os.environ, "DISABLE_AUTOUPDATER": "1"},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess_creation_flags(),
            timeout=10,
            check=False,
        )
    except OSError, subprocess.TimeoutExpired:
        return None


def read_cli_version(path: str) -> str:
    """Older Claude Code versions omit the version from SDK initialization."""
    result = _read_cli(path, "--version")
    if result is None or result.returncode != 0:
        return ""
    version = re.match(rb"^(\d+\.\d+\.\d+)(?:\s|$)", result.stdout)
    return version[1].decode("ascii") if version is not None else ""


def read_login_status(path: str) -> dict[str, Any]:
    """Keep only the public sign-in facts, even if the CLI emits account data."""
    status: dict[str, Any] = {"login_command": login_command(path)}
    result = _read_cli(
        path,
        "--setting-sources",
        "",
        "--settings",
        '{"disableAllHooks":true}',
        "auth",
        "status",
        "--json",
    )
    try:
        observation = json.loads(result.stdout) if result is not None else None
    except ValueError, RecursionError:
        observation = None
    if result is not None and isinstance(observation, dict):
        logged_in = observation.get("loggedIn")
        if (logged_in is True and result.returncode == 0) or (
            logged_in is False and result.returncode == 1
        ):
            latest = observation.get("loginExpiresAt")
            if isinstance(latest, str):
                try:
                    expires_at = parse_timestamp(latest)
                except ValueError:
                    pass
                else:
                    status["login_expires_at"] = format_canonical_timestamp(expires_at)
                    if expires_at <= datetime.now(UTC):
                        return {**status, "status": "expired"}
            return {
                **status,
                "status": "logged_in" if logged_in else "logged_out",
                "subscription_source": _subscription_source(observation) if logged_in else None,
            }
    return {**status, "status": "check_failed", "message": AUTH_CHECK_FAILED_MESSAGE}


def _subscription_source(observation: dict[str, Any]) -> bool | None:
    method = observation.get("authMethod")
    if (
        observation.get("apiProvider") not in (None, "firstParty")
        or observation.get("apiKeySource")
        or method in ("api_key", "api_key_helper", "third_party")
    ):
        return False
    # OAuth can report a signed-in account without identifying its billing.
    subscription = observation.get("subscriptionType")
    if (
        method in ("claude.ai", "oauth_token")
        and isinstance(subscription, str)
        and subscription.strip()
    ):
        return True
    return None

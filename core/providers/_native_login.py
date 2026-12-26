"""Reconcile native login probes and authentication evidence from active Runs."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from core.providers._claude_agent_sessions import ClaudeAgentSessions
from core.utils.errors import ConfigError
from core.utils.logging import get_logger
from core.utils.timestamps import parse_timestamp

if TYPE_CHECKING:
    from core.providers.runtime import ProviderRuntime

_LOGGER = get_logger("providers.runtime")


def auth_failed(runtime: ProviderRuntime, *, verified: bool) -> None:
    if runtime._catalog_refresh_closed:
        return
    runtime._claude_usage.clear()
    for provider_id, provider, connection in runtime._auto_refresh_targets():
        if provider.adapter != "claude_agent" or connection.type != "external":
            continue
        key = f"{provider_id}:{connection.id}"
        previous = runtime._external_status.get(key, {})
        if previous.get("status") in {"expired", "logged_out", "auth_rejected"}:
            continue
        if verified:
            set_status(
                runtime,
                key,
                {
                    **previous,
                    "connected": False,
                    "status": "auth_rejected",
                    "message": "Anthropic rejected the Claude Code sign-in.",
                },
            )
        else:
            # Retry SDK readiness if it could not authenticate during startup.
            runtime._external_refresh_at.pop(key, None)
        start_recheck(runtime, provider_id, key)


def start_recheck(runtime: ProviderRuntime, provider_id: str, key: str) -> None:
    runtime._external_login_checked_at.pop(key, None)
    task = runtime._external_recheck_tasks.get(key)
    if runtime._catalog_refresh_closed or (task is not None and not task.done()):
        return

    async def check() -> None:
        try:
            await runtime.refresh_external_connection(provider_id, key, status_only=True)
        except ConfigError:
            # Disconnect or replacement superseded this observation.
            return

    task = asyncio.create_task(check(), name="native-login-refresh")
    runtime._external_recheck_tasks[key] = task
    runtime._track_catalog_refresh(task)


def auth_succeeded(runtime: ProviderRuntime, subscription: bool) -> None:
    if runtime._catalog_refresh_closed:
        return
    for key, previous in tuple(runtime._external_status.items()):
        if previous.get("status") not in {"auth_rejected", "login_unverified"}:
            continue
        result = {
            **previous,
            "connected": True,
            "status": "ready",
            "subscription": subscription,
        }
        result.pop("message", None)
        set_status(runtime, key, result)


def set_status(runtime: ProviderRuntime, key: str, result: dict[str, Any]) -> None:
    public: dict[str, Any] = {
        field: result[field]
        for field in (
            "connected",
            "status",
            "message",
            "subscription",
            "login_command",
            "login_expires_at",
        )
        if field in result
    }
    if result.get("status") != "busy":
        reachable = bool(result.get("connected"))
        previous = runtime._connection_reachability.get(key)
        runtime._connection_reachability[key] = reachable
        if previous is True and not reachable:
            _LOGGER.warning(
                "Native Provider connection became unavailable (connection=%s status=%s)",
                key,
                result.get("status"),
            )
        elif previous is False and reachable:
            _LOGGER.info("Native Provider connection recovered (connection=%s)", key)
    if runtime._external_status.get(key) != public:
        runtime._external_status[key] = public
        runtime._notify_external_status_changed()


async def combine_login(
    sessions: ClaudeAgentSessions,
    login: dict[str, Any],
    previous: dict[str, Any],
    *,
    catalog: bool,
    recheck_rejected: bool,
) -> dict[str, Any]:
    state = login["status"]
    previous_state = previous.get("status")
    details: dict[str, Any] = {
        field: login[field] for field in ("login_command", "login_expires_at") if field in login
    }
    if state == "check_failed":
        # A local executable error establishes neither sign-out nor recovery.
        if previous_state in {"auth_rejected", "expired", "logged_out", "login_unverified"}:
            return {**previous, **details}
        return {"connected": False, **previous, **login}
    old_expiry = previous.get("login_expires_at", "")
    if state == "logged_out" and old_expiry and parse_timestamp(old_expiry) <= datetime.now(UTC):
        return {
            **details,
            "connected": False,
            "subscription": False,
            "status": "expired",
            "login_expires_at": old_expiry,
        }
    if state != "logged_in":
        return {"connected": False, "subscription": False, **login}

    subscription_source = login.get("subscription_source")
    new_expiry = details.get("login_expires_at", "")
    renewal = bool(old_expiry and new_expiry > old_expiry)
    awaiting_inference = previous_state in {"auth_rejected", "login_unverified"} and not renewal
    if (
        awaiting_inference
        and not recheck_rejected
        and (previous_state == "auth_rejected" or not catalog)
    ):
        result = {**previous, **details}
        if previous_state == "login_unverified" and not new_expiry:
            result.pop("login_expires_at", None)
        return result
    if (
        not awaiting_inference
        and not catalog
        and previous.get("connected")
        and subscription_source is not None
        and previous.get("subscription") is subscription_source
        and old_expiry == new_expiry
        and previous.get("login_command") == login.get("login_command")
    ):
        return {
            "connected": True,
            "status": "ready",
            "subscription": subscription_source,
            **details,
        }

    if awaiting_inference and not catalog:
        result = {**await sessions.probe(check_context=False), **details}
        result.pop("models", None)
    else:
        result = {**await sessions.probe(), **details}
    if previous_state in {"auth_rejected", "login_unverified"} and result.get("status") in {
        "busy",
        "unavailable",
    }:
        return dict(previous)
    if result.get("status") == "busy":
        return {
            **result,
            "connected": previous.get("connected", False),
            "subscription": previous.get("subscription", False),
        }
    if result.get("connected") and awaiting_inference:
        result.update(
            status="login_unverified",
            message="Claude Code reports signed in. Your next Run can confirm the sign-in.",
        )
    return result

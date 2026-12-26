"""Home Assistant: repeat safety and request failure messages."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

import httpx
import pytest
import respx

from tests.resources.extensions.homeassistant.homeassistant_test_support import (
    EXTENSION_NAME,
    HA_CALL_SERVICE_NAME,
    HA_GET_STATE_NAME,
    HA_LIST_ENTITIES_NAME,
    HA_LIST_SERVICES_NAME,
    HASS_URL,
    LiveSettings,
    assert_failure_envelope,
    assert_success_envelope,
    dispatch,
    load,
    no_sleep,
    tools_with_token,
)

_TURN_ON = {"domain": "light", "service": "turn_on", "entity_id": "light.kitchen"}


def _raise(error_type: type[httpx.TransportError]) -> Callable[[httpx.Request], httpx.Response]:
    def side_effect(request: httpx.Request) -> httpx.Response:
        raise error_type("fixture transport failure", request=request)

    return side_effect


# Reads repeat transient failures
@respx.mock
@pytest.mark.asyncio
async def test_unreachable_server_is_retried_then_reported_as_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    route = respx.get(f"{HASS_URL}/api/states").mock(side_effect=_raise(httpx.ConnectError))
    tools = tools_with_token()
    sleep_attempts = no_sleep(monkeypatch)

    result = await dispatch(tools, HA_LIST_ENTITIES_NAME, {})

    error = assert_failure_envelope(result, "home_assistant_error")
    assert len(route.calls) == 3  # 1 initial + 2 retries
    assert sleep_attempts == [0, 1]
    assert (error["retryable"], error["attempts_made"]) == (True, 3)
    assert error["message"] == (
        f"Could not reach Home Assistant at {HASS_URL} (ConnectError: fixture transport "
        "failure) after 3 attempts. Check that Home Assistant is running and that the server "
        "URL in Settings -> Integrations -> Extensions is right, then try again later."
    )


# 429 is refused for any method; 500 is retried only because the read is idempotent.
@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [429, 500])
async def test_transient_status_on_a_read_is_retried(
    monkeypatch: pytest.MonkeyPatch, status_code: int
) -> None:
    route = respx.get(f"{HASS_URL}/api/states").mock(
        side_effect=[
            httpx.Response(status_code, json={"message": "temporary failure"}),
            httpx.Response(
                200,
                json=[{"entity_id": "light.kitchen", "state": "off", "attributes": {}}],
            ),
        ]
    )
    tools = tools_with_token()
    sleep_attempts = no_sleep(monkeypatch)

    result = await dispatch(tools, HA_LIST_ENTITIES_NAME, {})

    assert assert_success_envelope(result)["count"] == 1
    assert len(route.calls) == 2
    assert sleep_attempts == [0]


@respx.mock
@pytest.mark.asyncio
async def test_read_failing_on_every_attempt_is_logged_and_reported_as_retryable(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    route = respx.get(f"{HASS_URL}/api/states").mock(
        return_value=httpx.Response(500, json={"message": "internal error"})
    )
    tools = tools_with_token()
    no_sleep(monkeypatch)
    logger_name = f"vbot.extensions.{EXTENSION_NAME}"

    with caplog.at_level(logging.WARNING, logger=logger_name):
        result = await dispatch(tools, HA_LIST_ENTITIES_NAME, {})

    error = assert_failure_envelope(result, "home_assistant_error")
    assert error["message"] == (
        "Home Assistant is busy or unavailable (HTTP 500: internal error) after 3 attempts. "
        "Try again later."
    )
    assert (error["retryable"], error["attempts_made"]) == (True, 3)
    assert len(route.calls) == 3
    assert any(
        record.levelno == logging.WARNING and record.name == logger_name
        for record in caplog.records
    )


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [401, 403])
async def test_rejected_token_is_not_retried_and_goes_to_the_user(status_code: int) -> None:
    route = respx.get(f"{HASS_URL}/api/states").mock(
        return_value=httpx.Response(status_code, json={"message": "Unauthorized"})
    )

    result = await dispatch(tools_with_token(), HA_LIST_ENTITIES_NAME, {})

    error = assert_failure_envelope(result, "home_assistant_error")
    assert len(route.calls) == 1
    assert error["message"] == (
        f"Home Assistant rejected the access token (HTTP {status_code}). Tell the user to "
        "check the Home Assistant token in Settings -> Integrations -> Extensions."
    )


@respx.mock
@pytest.mark.asyncio
async def test_non_json_answer_points_at_the_server_url() -> None:
    respx.get(f"{HASS_URL}/api/states").mock(return_value=httpx.Response(200, text="<html>"))

    result = await dispatch(tools_with_token(), HA_LIST_ENTITIES_NAME, {})

    error = assert_failure_envelope(result, "home_assistant_error")
    assert "points to Home Assistant" in error["message"]


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "path", "arguments", "payload"),
    [
        (HA_LIST_ENTITIES_NAME, "/api/states", {}, [{"message": "unexpected"}]),
        (
            HA_LIST_SERVICES_NAME,
            "/api/services",
            {},
            [{"domain": "light", "services": {"turn_on": []}}],
        ),
        (
            HA_GET_STATE_NAME,
            "/api/states/light.kitchen",
            {"entity_id": "light.kitchen"},
            {"entity_id": "light.hall", "state": "on"},
        ),
        (HA_GET_STATE_NAME, "/api/states/light.kitchen", {"entity_id": "light.kitchen"}, {}),
        (HA_CALL_SERVICE_NAME, "/api/services/light/turn_on", _TURN_ON, {"message": "unexpected"}),
        (
            HA_CALL_SERVICE_NAME,
            "/api/services/light/turn_on",
            _TURN_ON,
            [{"entity_id": "light.kitchen"}],
        ),
        (HA_CALL_SERVICE_NAME, "/api/services/light/turn_on", _TURN_ON, None),
    ],
)
async def test_unusable_success_response_cannot_confirm_a_state_or_action(
    tool: str,
    path: str,
    arguments: dict[str, Any],
    payload: Any,
) -> None:
    mutate = tool == HA_CALL_SERVICE_NAME
    route = respx.request("POST" if mutate else "GET", f"{HASS_URL}{path}").mock(
        return_value=httpx.Response(200, text="not JSON")
        if payload is None
        else httpx.Response(200, json=payload)
    )
    result = await dispatch(tools_with_token(), tool, arguments)
    error = assert_failure_envelope(result, "home_assistant_error")
    assert error["retryable"] is False and route.call_count == 1
    if mutate:
        assert 'ha_get_state {"entity_id":"light.kitchen"}' in error["message"]
        assert "before reporting success or repeating the service" in error["message"]


# Service calls repeat only requests that cannot have acted
@respx.mock
@pytest.mark.asyncio
async def test_json_redirect_does_not_confirm_or_retry_a_service_call() -> None:
    request = respx.post(f"{HASS_URL}/api/services/light/turn_on").mock(
        return_value=httpx.Response(
            302, headers={"Location": "/login"}, json={"message": "login required"}
        )
    )
    readback = respx.get(f"{HASS_URL}/api/states/light.kitchen").mock(
        return_value=httpx.Response(200, json={"entity_id": "light.kitchen", "state": "off"})
    )
    result = await dispatch(tools_with_token(), HA_CALL_SERVICE_NAME, _TURN_ON)

    assert assert_failure_envelope(result, "home_assistant_error")["retryable"] is False
    assert len(request.calls) == 1
    assert not readback.called


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [500, 502, 503, 504])
async def test_service_call_failing_while_running_is_not_repeated(status_code: int) -> None:
    # A POST service call may already have acted, so these statuses never repeat it.
    route = respx.post(f"{HASS_URL}/api/services/light/turn_on").mock(
        return_value=httpx.Response(status_code, json={"message": "boom"})
    )

    result = await dispatch(tools_with_token(), HA_CALL_SERVICE_NAME, _TURN_ON)

    error = assert_failure_envelope(result, "home_assistant_error")
    assert error["retryable"] is False
    assert "attempts_made" not in error
    assert len(route.calls) == 1
    assert error["message"] == (
        f"Home Assistant failed while running light.turn_on (HTTP {status_code}: boom); it may "
        'have partly run. Check with ha_get_state {"entity_id":"light.kitchen"} before calling '
        "it again."
    )


@respx.mock
@pytest.mark.asyncio
async def test_service_call_refused_as_busy_is_repeated(monkeypatch: pytest.MonkeyPatch) -> None:
    route = respx.post(f"{HASS_URL}/api/services/light/turn_on").mock(
        side_effect=[
            httpx.Response(429, json={"message": "busy"}),
            httpx.Response(200, json=[{"entity_id": "light.kitchen", "state": "on"}]),
        ]
    )
    tools = tools_with_token()
    no_sleep(monkeypatch)

    result = await dispatch(tools, HA_CALL_SERVICE_NAME, _TURN_ON)

    assert assert_success_envelope(result)["changed"] == 1
    assert len(route.calls) == 2


@respx.mock
@pytest.mark.asyncio
async def test_service_call_repeats_only_connections_that_never_opened(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unreachable = respx.post(f"{HASS_URL}/api/services/light/turn_on").mock(
        side_effect=_raise(httpx.ConnectError)
    )
    tools = tools_with_token()
    no_sleep(monkeypatch)

    refused = assert_failure_envelope(
        await dispatch(tools, HA_CALL_SERVICE_NAME, _TURN_ON), "home_assistant_error"
    )

    assert len(unreachable.calls) == 3
    assert "; light.turn_on was not called." in refused["message"]
    assert refused["retryable"] is True

    broken = respx.post(f"{HASS_URL}/api/services/light/turn_off").mock(
        side_effect=_raise(httpx.ReadTimeout)
    )
    uncertain = assert_failure_envelope(
        await dispatch(tools, HA_CALL_SERVICE_NAME, {**_TURN_ON, "service": "turn_off"}),
        "home_assistant_error",
    )

    assert len(broken.calls) == 1
    assert uncertain["retryable"] is False
    assert uncertain["message"] == (
        "The connection to Home Assistant failed after light.turn_off was sent (ReadTimeout: "
        "fixture transport failure), so it may or may not have run. Check with ha_get_state "
        '{"entity_id":"light.kitchen"} before calling it again.'
    )


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize("body_type", ["json", "text", "reason_phrase", "transport_error"])
async def test_token_never_appears_in_request_failures(
    caplog: pytest.LogCaptureFixture, body_type: str
) -> None:
    secret_prefix = "fixture-long-ha-token-"
    secret_token = secret_prefix + "a" * 350
    echoed = f"Proxy refused Bearer {secret_token}"
    responses: dict[str, httpx.Response | httpx.ReadError] = {
        "json": httpx.Response(502, json={"message": echoed}),
        "text": httpx.Response(502, text=echoed),
        "reason_phrase": httpx.Response(502, extensions={"reason_phrase": echoed.encode()}),
        "transport_error": httpx.ReadError(echoed),
    }
    respx.post(f"{HASS_URL}/api/services/light/turn_on").mock(side_effect=[responses[body_type]])
    _, tools = load(LiveSettings(token=secret_token))

    # LogManager routes foreign loggers (including httpx's own status line)
    # only at WARNING and above, and vBot's own records down to DEBUG.
    with caplog.at_level(logging.WARNING), caplog.at_level(logging.DEBUG, logger="vbot"):
        result = await dispatch(tools, HA_CALL_SERVICE_NAME, _TURN_ON)

    error = assert_failure_envelope(result, "home_assistant_error")
    assert secret_prefix not in error["message"]
    for record in caplog.records:
        assert secret_prefix not in record.getMessage()

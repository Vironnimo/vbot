"""Home Assistant: service listing and service calls through production dispatch."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
import respx

from tests.resources.extensions.homeassistant.homeassistant_test_support import (
    HA_CALL_SERVICE_NAME,
    HA_LIST_SERVICES_NAME,
    HASS_URL,
    assert_failure_envelope,
    assert_success_envelope,
    dispatch,
    model_text,
    no_sleep,
    request_body,
    tools_with_token,
)

_SERVICES: list[dict[str, Any]] = [
    {
        "domain": "light",
        "services": {
            "turn_on": {
                "name": "Turn on",
                "description": "Turns on one or more lights. Adjusts their properties as well.",
                "fields": {
                    "brightness_pct": {
                        "description": "Brightness in percent.",
                        "selector": {"number": {"min": 0, "max": 100, "unit_of_measurement": "%"}},
                    },
                    "rgb_color": {"example": "[255, 100, 100]", "selector": {"color_rgb": {}}},
                    "advanced_fields": {
                        "collapsed": True,
                        "fields": {
                            "flash": {
                                "selector": {"select": {"options": ["long", "short"]}},
                            },
                        },
                    },
                },
                "target": {"entity": [{"domain": ["light"]}]},
            },
            "turn_off": {"description": "Turns off one or more lights.", "fields": {}},
        },
    },
    {
        "domain": "climate",
        "services": {
            "set_temperature": {
                "description": "Sets the target temperature.",
                "fields": {
                    "temperature": {
                        "required": True,
                        "selector": {"number": {"min": 7, "max": 35}},
                    },
                    "hvac_mode": {
                        "selector": {
                            "select": {
                                "options": [
                                    {"label": "Off", "value": "off"},
                                    {"label": "Heat", "value": "heat"},
                                ]
                            }
                        }
                    },
                },
            },
        },
    },
    {
        "domain": "weather",
        "services": {
            "get_forecasts": {
                "description": "Gets weather forecasts.",
                "fields": {
                    "type": {"required": True, "selector": {"select": {"options": ["daily"]}}}
                },
                "response": {"optional": False},
            },
        },
    },
    {"domain": "shell_command", "services": {"run": {"description": "", "fields": {}}}},
]

_KITCHEN: dict[str, Any] = {
    "entity_id": "light.kitchen",
    "state": "on",
    "attributes": {"friendly_name": "Kitchen"},
}


def _mock_services() -> respx.Route:
    return respx.get(f"{HASS_URL}/api/services").mock(
        return_value=httpx.Response(200, json=_SERVICES)
    )


# ha_list_services
@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [{}, {"domain": []}])
async def test_list_services_without_domain_names_services_per_domain(
    arguments: dict[str, Any],
) -> None:
    _mock_services()
    tools = tools_with_token()

    result = await dispatch(tools, HA_LIST_SERVICES_NAME, arguments)

    data = assert_success_envelope(result)
    assert data["count"] == 4
    assert data["content"].splitlines() == [
        "climate: set_temperature",
        "light: turn_off, turn_on",
        "shell_command: blocked in vBot",
        "weather: get_forecasts",
    ]


@respx.mock
@pytest.mark.asyncio
async def test_list_services_with_domain_shows_compact_fields() -> None:
    _mock_services()
    tools = tools_with_token()

    light = assert_success_envelope(
        await dispatch(tools, HA_LIST_SERVICES_NAME, {"domain": " Light "})
    )
    climate = assert_success_envelope(
        await dispatch(tools, HA_LIST_SERVICES_NAME, {"domain": "climate"})
    )
    weather = assert_success_envelope(
        await dispatch(tools, HA_LIST_SERVICES_NAME, {"domain": "weather"})
    )

    assert light["count"] == 2
    assert light["content"].splitlines() == [
        "turn_off: Turns off one or more lights.",
        "turn_on: Turns on one or more lights. Fields: brightness_pct (0-100 %), "
        "rgb_color (e.g. [255, 100, 100]), flash (long|short)",
    ]
    assert climate["content"] == (
        "set_temperature: Sets the target temperature. Fields: temperature* (7-35), "
        "hvac_mode (off|heat)"
    )
    assert weather["content"].endswith("Fields: type* (daily) Returns data.")
    full = assert_success_envelope(
        await dispatch(tools, HA_LIST_SERVICES_NAME, {"domain": "light"}, programmatic=True)
    )
    assert "Adjusts their properties as well." in full["content"]
    assert "Brightness in percent." in full["content"]

    # Unsupported option metadata cannot supply a real list of choices.
    fields = {
        "mode": {"selector": {"select": {"options": 5}}},
        "preset": {"selector": {"select": {"options": "home"}}},
    }
    respx.get(f"{HASS_URL}/api/services").mock(
        return_value=httpx.Response(
            200, json=[{"domain": "climate", "services": {"set": {"fields": fields}}}]
        )
    )
    partial = assert_success_envelope(
        await dispatch(tools, HA_LIST_SERVICES_NAME, {"domain": "climate"})
    )
    assert partial["content"] == "set Fields: mode (select), preset (select)"


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments",
    [{"domain": "light", "service": "turn_on"}, {"domain": "light.turn_on"}],
)
async def test_list_services_shows_one_service_with_field_descriptions(
    arguments: dict[str, Any],
) -> None:
    _mock_services()
    tools = tools_with_token()

    data = assert_success_envelope(await dispatch(tools, HA_LIST_SERVICES_NAME, arguments))

    assert data["content"].splitlines() == [
        "light.turn_on: Turns on one or more lights. Adjusts their properties as well.",
        "- brightness_pct (0-100 %): Brightness in percent.",
        "- rgb_color (e.g. [255, 100, 100])",
        "- flash (long|short)",
    ]


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (
            {"domain": "lights"},
            "Home Assistant has no domain lights. Close domains: light; list one with "
            'ha_list_services {"domain":"light"}.',
        ),
        (
            {"domain": "light", "service": "turn_onn"},
            "Home Assistant has no service light.turn_onn. Services of light: turn_off, turn_on. "
            'If you mean turn_on, call ha_list_services {"domain":"light","service":"turn_on"}.',
        ),
    ],
)
async def test_list_services_unknown_names_list_close_ones(
    arguments: dict[str, Any], message: str
) -> None:
    _mock_services()
    tools = tools_with_token()

    result = await dispatch(tools, HA_LIST_SERVICES_NAME, arguments)

    assert assert_failure_envelope(result, "service_not_found")["message"] == message


# ha_call_service
@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("requested", "returned", "expected_brightness", "expected_percentage"),
    [
        ({"brightness": 128}, {"brightness": 128}, "128", None),
        ({"brightness_pct": 60}, {"brightness": 128}, "128", "50.2%"),
        ({"brightness_pct": 0}, {"brightness": 0}, "0", "0%"),
        ({"brightness_pct": 60}, {}, None, None),
        ({"brightness_pct": 60}, {"brightness": None}, None, None),
        ({"brightness_pct": 60}, {"brightness": True}, "true", None),
        ({"brightness_pct": 60}, {"brightness": "128"}, "128", None),
        ({"brightness_pct": 60}, {"brightness": 256}, "256", None),
    ],
)
async def test_call_service_reports_changed_states_as_lines(
    requested: dict[str, Any],
    returned: dict[str, Any],
    expected_brightness: str | None,
    expected_percentage: str | None,
) -> None:
    route = respx.post(f"{HASS_URL}/api/services/light/turn_on").mock(
        return_value=httpx.Response(
            200,
            json=[
                {"entity_id": "light.living_room", "state": "off", "attributes": {}},
                {
                    "entity_id": "light.living_room",
                    "state": "on",
                    "attributes": {"friendly_name": "Living Room", **returned},
                },
            ],
        )
    )
    tools = tools_with_token()

    result = await dispatch(
        tools,
        HA_CALL_SERVICE_NAME,
        {
            "domain": "light",
            "service": "turn_on",
            "entity_id": "light.living_room",
            "data": requested,
        },
    )

    data = assert_success_envelope(result)
    assert request_body(route) == {**requested, "entity_id": "light.living_room"}
    assert len(respx.calls) == 1
    assert data["service"] == "light.turn_on"
    assert data["changed"] == 1
    assert "light.living_room: on" in data["content"]
    assert "light.living_room: off" not in data["content"]
    text = model_text(result)
    assert "brightness" in text
    if expected_brightness is None:
        assert "brightness=" not in text
    else:
        assert f"brightness={expected_brightness}" in text
    if expected_percentage is None:
        assert "%" not in text
    else:
        assert expected_percentage in text
        assert "60%" not in text


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "path", "body"),
    [
        # Home Assistant YAML: action, target, data
        (
            {
                "action": "light.turn_on",
                "target": {"entity_id": "light.kitchen", "area_id": "kitchen"},
                "data": {"brightness_pct": 50},
            },
            "/api/services/light/turn_on",
            {"brightness_pct": 50, "area_id": "kitchen", "entity_id": "light.kitchen"},
        ),
        (
            {"domain": "light", "service": "turn_off", "service_data": {"transition": 2}},
            "/api/services/light/turn_off",
            {"transition": 2},
        ),
        # One qualified name in either field
        ({"service": "Light.Turn_On"}, "/api/services/light/turn_on", {}),
        ({"domain": "light.turn_on"}, "/api/services/light/turn_on", {}),
        ({"domain": "light", "service": "light.turn_on"}, "/api/services/light/turn_on", {}),
        # An empty target adds nothing to independently targeted calls.
        (
            {"action": "light.turn_on", "target": {}, "entity_id": "light.kitchen"},
            "/api/services/light/turn_on",
            {"entity_id": "light.kitchen"},
        ),
        (
            {"action": "light.turn_on", "target": "", "data": {"entity_id": "light.kitchen"}},
            "/api/services/light/turn_on",
            {"entity_id": "light.kitchen"},
        ),
        (
            {"action": "light.turn_on", "target": [], "data": {"area_id": "kitchen"}},
            "/api/services/light/turn_on",
            {"area_id": "kitchen"},
        ),
        # Empty optional data requests the same service without extra fields.
        (
            {"domain": "light", "service": "turn_on", "data": []},
            "/api/services/light/turn_on",
            {},
        ),
        # Identifier spelling, JSON-string data, and a service without its domain
        (
            {"domain": " LIGHT ", "service": "Turn On", "entity_id": "Light.Kitchen"},
            "/api/services/light/turn_on",
            {"entity_id": "light.kitchen"},
        ),
        (
            {"domain": "light", "service": "turn_on", "data": '{"brightness_pct": 20}'},
            "/api/services/light/turn_on",
            {"brightness_pct": 20},
        ),
        (
            {"service": "toggle", "entity_id": "light.kitchen"},
            "/api/services/light/toggle",
            {"entity_id": "light.kitchen"},
        ),
        # Several entities as a list, a comma-separated string, or nested data
        (
            {"domain": "light", "service": "turn_off", "entity_id": ["light.a", "light.b"]},
            "/api/services/light/turn_off",
            {"entity_id": ["light.a", "light.b"]},
        ),
        (
            {"domain": "light", "service": "turn_off", "entity_id": "light.a, light.b"},
            "/api/services/light/turn_off",
            {"entity_id": ["light.a", "light.b"]},
        ),
        (
            {
                "domain": "light",
                "service": "turn_on",
                "entity_id": "light.a",
                "data": {"entity_id": "LIGHT.A", "brightness": 1},
            },
            "/api/services/light/turn_on",
            {"brightness": 1, "entity_id": "light.a"},
        ),
    ],
)
async def test_call_service_reads_other_call_shapes_exactly(
    arguments: dict[str, Any], path: str, body: dict[str, Any]
) -> None:
    route = respx.post(url__startswith=f"{HASS_URL}/api/services/").mock(
        return_value=httpx.Response(200, json=[_KITCHEN])
    )
    respx.get(url__startswith=f"{HASS_URL}/api/states/").mock(
        return_value=httpx.Response(200, json=_KITCHEN)
    )
    tools = tools_with_token()

    result = await dispatch(tools, HA_CALL_SERVICE_NAME, arguments)

    assert result["ok"], result["error"]
    assert route.call_count == 1
    assert route.calls[0].request.url.path == path
    assert request_body(route) == body


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "fragment"),
    [
        (
            {"domain": "switch", "service": "light.turn_on", "target": {"area_id": "hall"}},
            "keeping the target and data",
        ),
        (
            {"domain": "light.turn_on", "service": "turn_off"},
            "name different services",
        ),
        (
            {
                "domain": "light",
                "service": "turn_on",
                "entity_id": "light.living_room",
                "data": {"entity_id": "light.kitchen"},
            },
            "Choose the intended target",
        ),
        (
            {
                "action": "light.turn_on",
                "entity_id": "light.a",
                "target": {"entity_id": "light.b"},
            },
            'entity_id "light.a" and target.entity_id "light.b" name different entities',
        ),
        (
            {
                "action": "light.turn_on",
                "target": {"area_id": "kitchen"},
                "data": {"area_id": "hall"},
            },
            "target.area_id and data.area_id differ",
        ),
        (
            {"service": "turn_off", "entity_id": "light.a,switch.b"},
            'use "domain":"homeassistant" with service "turn_off"',
        ),
        ({"service": "turn_on"}, "domain is missing"),
        ({"domain": "light"}, "service is missing"),
        ({"domain": "light", "service": "turn_on", "entity_id": ""}, '"entity_id" is empty'),
        ({"domain": "light", "service": "turn_on", "entity_id": []}, '"entity_id" is empty'),
        ({"domain": "light/../x", "service": "turn_on"}, "is not a Home Assistant domain name"),
        ({"domain": "42", "service": "turn_on"}, "is not a Home Assistant domain name"),
        ({"domain": "light", "service": "turn/on"}, "is not a Home Assistant service name"),
        ({"action": "light.turn_on", "area": "kitchen"}, '"area"'),
        ({"action": "light.turn_on", "label": "kitchen"}, '"label"'),
        ({"action": "light.turn_on", "labels": ["kitchen"]}, '"labels"'),
        ({"action": "light.turn_on", "labels": []}, '"labels"'),
        ({"action": "light.turn_on", "label": ""}, '"label"'),
        ({"request": {"action": "light.turn_on", "areaIds": None}}, '"areaIds"'),
        ({"action": "light.turn_on", "devices": "fan"}, '"devices"'),
        ({"action": "light.turn_on", "floorid": "upstairs"}, '"floorid"'),
        ({"action": "light.turn_on", "target": {"floor": "1"}}, "target cannot hold floor"),
        ({"action": "light.turn_on", "target": ""}, "target is empty"),
        ({"action": "light.turn_on", "target": {}, "data": {"brightness": 1}}, "target is empty"),
        ({"action": "light.turn_on", "target": {}, "data": {"area_id": []}}, "area_id"),
        ({"action": "light.turn_on", "target": {}, "entity_id": None}, "entity_id"),
        (
            {
                "action": "light.turn_on",
                "target": '{"entity_id":"light.one","entity_id":"light.two"}',
            },
            "one intended value per field",
        ),
        ({"action": "light.turn_on", "target": {"area_id": []}}, "area_id needs a target id"),
        ({"action": "light.turn_on", "data": {"device_id": [""]}}, "device_id needs a target id"),
        ({"action": "light.turn_on", "target": {"entity_id": [None]}}, "takes entity ids"),
        (
            {"domain": "light", "service": "turn_on", "data": {"entity_id": "light/../sensor"}},
            "Find ids with ha_list_entities {}.",
        ),
    ],
)
async def test_call_service_refuses_unclear_calls_before_any_request(
    arguments: dict[str, Any], fragment: str
) -> None:
    tools = tools_with_token()

    result = await dispatch(tools, HA_CALL_SERVICE_NAME, arguments)

    error = assert_failure_envelope(result, "invalid_arguments")
    assert error["message"].startswith("ha_call_service was not run")
    assert fragment in error["message"]
    assert not respx.calls


@respx.mock
@pytest.mark.asyncio
async def test_call_service_refuses_blocked_domains_in_any_spelling() -> None:
    tools = tools_with_token()
    calls = [
        {"domain": "shell_command", "service": "run"},
        {"service": "SHELL_COMMAND.RUN"},
        *(
            {"domain": domain, "service": "run"}
            for domain in ("command_line", "python_script", "pyscript", "hassio", "rest_command")
        ),
    ]

    for arguments in calls:
        error = assert_failure_envelope(
            await dispatch(tools, HA_CALL_SERVICE_NAME, arguments), "blocked_domain"
        )
        assert "was not called. Tell the user if they need it." in error["message"]
    assert not respx.calls


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entity_id", "fragment"),
    [
        (
            "Kitchen",
            'if you mean it, call ha_call_service {"domain":"light","service":"turn_on",'
            '"entity_id":"light.kitchen"}.',
        ),
        (
            "light.a,Kitchen",
            '{"domain":"light","service":"turn_on","entity_id":"light.a,light.kitchen"}',
        ),
        ("light.", 'Find the id with ha_list_entities {"domain":"light"}.'),
        ("garage door", 'Find the id with ha_list_entities {"area":"garage door"}.'),
    ],
)
async def test_call_service_names_candidates_instead_of_acting_on_a_name(
    entity_id: str, fragment: str
) -> None:
    post = respx.post(url__startswith=f"{HASS_URL}/api/services/")
    respx.get(f"{HASS_URL}/api/states").mock(return_value=httpx.Response(200, json=[_KITCHEN]))
    tools = tools_with_token()

    result = await dispatch(
        tools,
        HA_CALL_SERVICE_NAME,
        {"domain": "light", "service": "turn_on", "entity_id": entity_id},
    )

    error = assert_failure_envelope(result, "invalid_arguments")
    assert fragment in error["message"]
    assert post.called is False


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("requested", "state", "service", "changed"),
    [
        ({}, "on", "turn_on", False),
        ({"brightness_pct": 50}, "on", "turn_on", False),
        ({}, "off", "turn_off", False),
        ({}, "unavailable", "turn_off", False),
        ({}, "unknown", "turn_off", False),
        ({}, "unavailable", "turn_off", True),
    ],
)
async def test_call_service_reports_observed_target_state(
    requested: dict[str, Any], state: str, service: str, changed: bool
) -> None:
    current = {
        **_KITCHEN,
        "state": state,
        "attributes": {**_KITCHEN["attributes"], "brightness": 128},
    }
    respx.post(f"{HASS_URL}/api/services/light/{service}").mock(
        return_value=httpx.Response(200, json=[current] if changed else [])
    )
    if not changed:
        respx.get(f"{HASS_URL}/api/states/light.kitchen").mock(
            return_value=httpx.Response(200, json=current)
        )
    tools = tools_with_token()

    result = await dispatch(
        tools,
        HA_CALL_SERVICE_NAME,
        {
            "domain": "light",
            "service": service,
            "entity_id": "light.kitchen",
            "data": requested,
        },
    )

    data = assert_success_envelope(result)
    assert len(respx.calls) == (1 if changed else 2)
    assert data["service"] == f"light.{service}"
    assert data["changed"] == int(changed)
    assert f"light.kitchen: {state}" in data["content"]
    assert ("[unchanged]" in data["content"]) is not changed
    if state in {"unavailable", "unknown"}:
        assert data["unconfirmed"] == ["light.kitchen"]
    else:
        assert "unconfirmed" not in data
    if requested:
        assert "brightness=128" in data["content"]
        assert "50.2%" in data["content"]
    else:
        assert "brightness" not in data["content"]


_WHITE = {
    "brightness": 128,
    "color_temp_kelvin": 3000,
    "rgb_color": [255, 167, 87],
    "hs_color": [28.6, 65.9],
    "effect": None,
}
_RED = {
    "brightness": 128,
    "color_temp_kelvin": None,
    "rgb_color": [255, 41, 20],
    "hs_color": [5.1, 92.2],
}


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize(
    ("requested", "reported", "unreported"),
    [
        # A light that still answers with its white values from before the color command
        ({"rgb_color": [255, 40, 20]}, _WHITE, ["rgb_color"]),
        ({"hs_color": [5, 92], "brightness_pct": 50}, _WHITE, ["hs_color"]),
        ({"color_name": "red"}, _WHITE, ["color_name"]),
        ({"color_temp_kelvin": 4000}, _RED, ["color_temp_kelvin"]),
        ({"brightness_pct": 90, "effect": "Candle"}, _WHITE, ["brightness_pct", "effect"]),
        # Reached values, with the rounding devices apply
        ({"rgb_color": [255, 40, 20]}, _RED, []),
        ({"rgb_color": [128, 20, 10]}, _RED, []),
        ({"hs_color": [359, 93]}, {"hs_color": [2.0, 91.0]}, []),
        ({"color_name": "Dark Orange"}, {"rgb_color": [255, 141, 2]}, []),
        ({"color_temp_kelvin": 3030, "effect": "none"}, _WHITE, []),
        # Fields without a comparable attribute never count as a difference
        ({"transition": 2, "color_name": "homeassistant"}, _WHITE, []),
        ({"rgb_color": [255, 40, 20]}, {"rgb_color": None}, []),
    ],
)
async def test_call_service_separates_values_not_reported_yet_from_unchanged(
    requested: dict[str, Any], reported: dict[str, Any], unreported: list[str], changed: bool
) -> None:
    current = {**_KITCHEN, "attributes": {**_KITCHEN["attributes"], **reported}}
    respx.post(f"{HASS_URL}/api/services/light/turn_on").mock(
        return_value=httpx.Response(200, json=[current] if changed else [])
    )
    if not changed:
        respx.get(f"{HASS_URL}/api/states/light.kitchen").mock(
            return_value=httpx.Response(200, json=current)
        )

    data = assert_success_envelope(
        await dispatch(
            tools_with_token(),
            HA_CALL_SERVICE_NAME,
            {
                "domain": "light",
                "service": "turn_on",
                "entity_id": "light.kitchen",
                "data": requested,
            },
        )
    )

    assert data["changed"] == int(changed)
    assert data.get("unconfirmed", []) == (["light.kitchen"] if unreported else [])
    assert ("[unchanged]" in data["content"]) is (not changed and not unreported)
    if unreported:
        assert ", ".join(unreported) in data["note"]


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize("read_failure", ["http", "timeout", "json", "state"])
@pytest.mark.parametrize("changed", [False, True])
async def test_call_service_preserves_acceptance_when_target_readback_fails(
    monkeypatch: pytest.MonkeyPatch, read_failure: str, changed: bool
) -> None:
    post = respx.post(f"{HASS_URL}/api/services/light/turn_on").mock(
        return_value=httpx.Response(200, json=[_KITCHEN] if changed else [])
    )
    if not changed:
        respx.get(f"{HASS_URL}/api/states/light.kitchen").mock(
            return_value=httpx.Response(200, json=_KITCHEN)
        )
    check = respx.get(f"{HASS_URL}/api/states/light.hall")
    if read_failure == "http":
        check.mock(return_value=httpx.Response(503, json={"message": "Unavailable"}))
    elif read_failure == "timeout":
        check.mock(side_effect=httpx.ReadTimeout("fixture read timeout"))
    elif read_failure == "json":
        check.mock(return_value=httpx.Response(200, text="not JSON"))
    else:
        check.mock(return_value=httpx.Response(200, json={"entity_id": "light.hall"}))
    tools = tools_with_token()
    no_sleep(monkeypatch)

    data = assert_success_envelope(
        await dispatch(
            tools,
            HA_CALL_SERVICE_NAME,
            {"domain": "light", "service": "turn_on", "entity_id": "light.kitchen,light.hall"},
        )
    )

    assert post.call_count == 1
    assert check.call_count == (3 if read_failure in {"http", "timeout"} else 1)
    assert data["service"] == "light.turn_on"
    assert data["changed"] == int(changed)
    assert data["unconfirmed"] == ["light.hall"]
    assert "light.kitchen: on" in data["content"]
    assert "light.hall:" in data["content"]


@respx.mock
@pytest.mark.asyncio
async def test_call_service_reports_targets_beyond_readback_limit() -> None:
    targets = [f"light.target_{index}" for index in range(12)]
    post = respx.post(f"{HASS_URL}/api/services/light/turn_off").mock(
        return_value=httpx.Response(
            200, json=[{**_KITCHEN, "entity_id": targets[0], "state": "off"}]
        )
    )
    for entity in targets[1:11]:
        respx.get(f"{HASS_URL}/api/states/{entity}").mock(
            return_value=httpx.Response(200, json={**_KITCHEN, "entity_id": entity, "state": "off"})
        )
    unchecked = respx.get(f"{HASS_URL}/api/states/{targets[-1]}").mock(
        return_value=httpx.Response(200, json={})
    )

    data = assert_success_envelope(
        await dispatch(
            tools_with_token(),
            HA_CALL_SERVICE_NAME,
            {"domain": "light", "service": "turn_off", "entity_id": targets},
        )
    )

    assert post.call_count == 1
    assert unchecked.call_count == 0
    assert len(respx.calls) == 11
    assert data["changed"] == 1
    assert data["unconfirmed"] == [targets[-1]]
    assert all(f"{entity}: off" in data["content"] for entity in targets[:-1])


@respx.mock
@pytest.mark.asyncio
async def test_call_service_on_a_missing_entity_names_close_entities() -> None:
    respx.post(f"{HASS_URL}/api/services/light/turn_on").mock(
        return_value=httpx.Response(200, json=[])
    )
    respx.get(f"{HASS_URL}/api/states/light.kitchn").mock(
        return_value=httpx.Response(404, json={"message": "Entity not found."})
    )
    respx.get(f"{HASS_URL}/api/states").mock(return_value=httpx.Response(200, json=[_KITCHEN]))
    tools = tools_with_token()

    result = await dispatch(
        tools,
        HA_CALL_SERVICE_NAME,
        {"domain": "light", "service": "turn_on", "entity_id": "light.kitchn"},
    )

    error = assert_failure_envelope(result, "entity_not_found")
    assert "accepted light.turn_on" in error["message"]
    assert "Could not find light.kitchn" in error["message"]
    assert 'ha_get_state {"entity_id":"light.kitchen"}' in error["message"]

    mixed = assert_success_envelope(
        await dispatch(
            tools,
            HA_CALL_SERVICE_NAME,
            {"action": "light.turn_on", "target": {"entity_id": "light.kitchn", "area_id": "hall"}},
        )
    )
    assert mixed["changed"] == 0 and "light.kitchn" in mixed["note"]


@respx.mock
@pytest.mark.asyncio
async def test_call_service_with_one_missing_entity_of_several_reports_both() -> None:
    respx.post(f"{HASS_URL}/api/services/light/turn_off").mock(
        return_value=httpx.Response(200, json=[{**_KITCHEN, "state": "off"}])
    )
    respx.get(f"{HASS_URL}/api/states/light.hall").mock(
        return_value=httpx.Response(404, json={"message": "Entity not found."})
    )
    tools = tools_with_token()

    result = await dispatch(
        tools,
        HA_CALL_SERVICE_NAME,
        {"domain": "light", "service": "turn_off", "entity_id": "light.kitchen,light.hall"},
    )

    data = assert_success_envelope(result)
    assert data["changed"] == 1 and data["content"] == "light.kitchen: off (Kitchen)"
    assert "light.hall" in data["note"] and 'ha_list_entities {"domain":"light"}' in data["note"]


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "code", "message"),
    [
        (
            {"domain": "light", "service": "turn_onn", "entity_id": "light.kitchen"},
            "service_not_found",
            "Home Assistant has no service light.turn_onn, so light.turn_onn was not called. "
            "Services of light: turn_off, turn_on. If you mean turn_on, call ha_call_service "
            '{"domain":"light","service":"turn_on","entity_id":"light.kitchen"}.',
        ),
        (
            {"domain": "lights", "service": "turn_on"},
            "service_not_found",
            "Home Assistant has no domain lights, so lights.turn_on was not called. Close "
            'domains: light; list one with ha_list_services {"domain":"light"}.',
        ),
        (
            {"domain": "light", "service": "turn_on", "data": {"brightness": "max"}},
            "home_assistant_error",
            "Home Assistant rejected light.turn_on (HTTP 400: expected int). Check its fields "
            'with ha_list_services {"domain":"light","service":"turn_on"}.',
        ),
    ],
)
async def test_rejected_service_calls_name_the_next_call(
    arguments: dict[str, Any], code: str, message: str
) -> None:
    respx.post(url__startswith=f"{HASS_URL}/api/services/").mock(
        return_value=httpx.Response(400, json={"message": "expected int"})
    )
    _mock_services()
    tools = tools_with_token()

    result = await dispatch(tools, HA_CALL_SERVICE_NAME, arguments)

    error = assert_failure_envelope(result, code)
    assert error["message"] == message
    assert error["retryable"] is False


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize("detail", ["Bad Request", "Unexpected return_response in device data"])
async def test_bare_bad_request_names_the_service_fields(detail: str) -> None:
    post = respx.post(f"{HASS_URL}/api/services/light/turn_on").mock(
        return_value=httpx.Response(400, text=f"400: {detail}")
    )
    _mock_services()
    tools = tools_with_token()

    result = await dispatch(
        tools, HA_CALL_SERVICE_NAME, {"domain": "light", "service": "turn_on", "data": {"x": 1}}
    )

    message = assert_failure_envelope(result, "home_assistant_error")["message"]
    assert (
        detail in message and 'ha_list_services {"domain":"light","service":"turn_on"}' in message
    )
    assert post.call_count == 1


@respx.mock
@pytest.mark.asyncio
async def test_data_only_service_is_asked_for_its_response_once() -> None:
    refusal = {
        "message": "Service call requires responses but caller did not ask for responses. "
        "Add ?return_response to query parameters."
    }
    forecast = {"weather.home": {"forecast": [{"condition": "sunny"}]}}
    route = respx.post(url__startswith=f"{HASS_URL}/api/services/weather/get_forecasts").mock(
        side_effect=[
            httpx.Response(400, json=refusal),
            httpx.Response(200, json={"changed_states": [], "service_response": forecast}),
        ]
    )
    tools = tools_with_token()

    result = await dispatch(
        tools,
        HA_CALL_SERVICE_NAME,
        {"action": "weather.get_forecasts", "data": {"type": "daily"}},
    )

    data = assert_success_envelope(result)
    assert [call.request.url.query for call in route.calls] == [b"", b"return_response"]
    assert data == {
        "service": "weather.get_forecasts",
        "changed": 0,
        "note": "Home Assistant reported no entity state changes.",
        "response": forecast,
    }

    for explicitly_requested in (True, False):
        missing = httpx.Response(200, json={"changed_states": []})
        responses = (
            [missing] if explicitly_requested else [httpx.Response(400, json=refusal), missing]
        )
        route.mock(side_effect=responses)
        prior = route.call_count
        data = assert_success_envelope(
            await dispatch(
                tools,
                HA_CALL_SERVICE_NAME,
                {"action": "weather.get_forecasts", "return_response": explicitly_requested},
            )
        )
        assert route.call_count - prior == len(responses)
        assert "omitted the requested service response" in data["response_note"]
        assert "response" not in data

    route.mock(
        return_value=httpx.Response(200, json={"changed_states": [], "service_response": None})
    )
    data = assert_success_envelope(
        await dispatch(
            tools,
            HA_CALL_SERVICE_NAME,
            {"action": "weather.get_forecasts", "return_response": True},
        )
    )
    assert data["response"] is None and "response_note" not in data


@respx.mock
@pytest.mark.asyncio
async def test_return_response_on_a_service_without_data_says_to_drop_it() -> None:
    route = respx.post(url__startswith=f"{HASS_URL}/api/services/light/turn_on").mock(
        return_value=httpx.Response(
            400,
            json={
                "message": "Service does not support responses. "
                "Remove return_response from request."
            },
        )
    )
    tools = tools_with_token()

    result = await dispatch(
        tools,
        HA_CALL_SERVICE_NAME,
        {"domain": "light", "service": "turn_on", "return_response": "true"},
    )

    error = assert_failure_envelope(result, "invalid_arguments")
    assert "Call it again without return_response." in error["message"]
    assert route.call_count == 1 and route.calls[0].request.url.query == b"return_response"

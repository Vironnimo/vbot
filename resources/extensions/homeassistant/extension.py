"""Home Assistant bundled extension — 4 LLM-callable REST-API tools.

Thin HTTP wrappers around the built-in Home Assistant REST API
(``{url}/api/``). The tools are always registered; a readiness predicate on
each keeps them invisible in the prompt, the provider definitions, and the tool
pickers until ``HASS_TOKEN`` resolves to a non-empty string. The token
(credential ``HASS_TOKEN``) and the server URL (extension config field
``url``) are read **live** on every call, so setting either through Settings →
Extensions takes effect without a restart.

``_arguments`` repairs call shapes before validation; ``_listing`` renders the
REST payloads as short text lines. Failures name the exact next call.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Callable
from typing import Any

from core.tools.tools import (
    JsonObject,
    ToolContext,
    ToolDisplay,
    tool_failure,
    tool_success,
)

from ._arguments import (
    ENTITY_ID_RE,
    TARGET_FIELDS,
    call_service_normalizer,
    call_text,
    get_state_normalizer,
    list_entities_normalizer,
    list_services_normalizer,
    split_entity_ids,
)
from ._http import _REFUSED_STATUSES, HomeAssistantClient, _Failure
from ._listing import (
    LINE_LIMIT,
    area_suggestions,
    candidate_text,
    close_names,
    domain_overview,
    entity_candidates,
    entity_line,
    matches_area,
    service_detail,
    service_line,
    states,
    valid_state,
)
from ._requested import unreported_fields
from ._wakeword import WakewordCommands

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_DEFAULT_HASS_URL = "http://homeassistant.local:8123"

# Unchanged service targets whose current state a service result reports.
_TARGET_CHECK_LIMIT = 10
_RESPONSE_CHARACTERS = 16000
_UNKNOWN_STATES = ("unavailable", "unknown")

# Values that could be a mistyped name, worth looking up for candidates.
_NAME_LIKE_RE = re.compile(r"^[\w .'()-]+$")

# Domains that can execute arbitrary code or enable SSRF.
_BLOCKED_DOMAINS = frozenset(
    {
        "shell_command",
        "command_line",
        "python_script",
        "pyscript",
        "hassio",
        "rest_command",
    }
)

# ---------------------------------------------------------------------------
# Tool metadata
# ---------------------------------------------------------------------------

HA_LIST_ENTITIES_NAME = "ha_list_entities"
HA_LIST_ENTITIES_DESCRIPTION = (
    "List Home Assistant entity ids, states and names. "
    "Large unfiltered lists show counts by domain."
)
HA_LIST_ENTITIES_PARAMETERS: JsonObject = {
    "type": "object",
    "properties": {
        "domain": {
            "type": "string",
            "description": "Entity domain, such as light or sensor. Omit for all.",
        },
        "area": {
            "type": "string",
            "description": "Text to find in entity names and ids, such as kitchen. Omit for all.",
        },
    },
    "required": [],
}

HA_GET_STATE_NAME = "ha_get_state"
HA_GET_STATE_DESCRIPTION = "Get one Home Assistant entity's state and attributes."
HA_GET_STATE_PARAMETERS: JsonObject = {
    "type": "object",
    "properties": {
        "entity_id": {
            "type": "string",
            "minLength": 1,
            "description": "Entity id, such as light.kitchen.",
        },
    },
    "required": ["entity_id"],
}

HA_LIST_SERVICES_NAME = "ha_list_services"
HA_LIST_SERVICES_DESCRIPTION = "List Home Assistant services and their fields (* required)."
HA_LIST_SERVICES_PARAMETERS: JsonObject = {
    "type": "object",
    "properties": {
        "domain": {
            "type": "string",
            "description": (
                "A domain such as light, or domain.service for one service's fields. "
                "Omit for all domains."
            ),
        },
    },
    "required": [],
}

HA_CALL_SERVICE_NAME = "ha_call_service"
HA_CALL_SERVICE_DESCRIPTION = (
    "Call a Home Assistant service. Returns reported entity state changes and any service response."
)
HA_TOOL_FAMILY = "home_assistant"
HA_CALL_SERVICE_PARAMETERS: JsonObject = {
    "type": "object",
    "properties": {
        "domain": {
            "type": "string",
            "description": "Service domain, such as light.",
        },
        "service": {
            "type": "string",
            "description": "Service name, such as turn_on.",
        },
        "entity_id": {
            "type": "string",
            "description": (
                "Target entity id, such as light.kitchen; several separated by commas. "
                "Omit for services without a target."
            ),
        },
        "data": {
            "type": "object",
            "description": (
                'Service fields such as {"brightness_pct":50}, or target selectors such as area_id.'
            ),
        },
    },
    "required": ["domain", "service"],
}

_LIST_SERVICES_UNADVERTISED: JsonObject = {"service": {"type": "string"}}
_CALL_SERVICE_UNADVERTISED: JsonObject = {"return_response": {"type": "boolean"}}

# ---------------------------------------------------------------------------
# Requests and their failures
# ---------------------------------------------------------------------------


def _attempts(failure: _Failure) -> str:
    return f" after {failure.attempts} attempts" if failure.attempts > 1 else ""


def _failure_result(
    failure: _Failure,
    hass_url: str,
    *,
    effect: str | None = None,
    check: str | None = None,
) -> JsonObject:
    """Return a failed request's result; ``effect`` names a service call that may have run."""
    status, detail = failure.status, failure.detail
    settings = "the server URL in Settings -> Integrations -> Extensions"
    if status in (401, 403):
        message = (
            f"Home Assistant rejected the access token (HTTP {status}). Tell the user to check "
            "the Home Assistant token in Settings -> Integrations -> Extensions."
        )
    elif failure.invalid_json and effect:
        message = (
            f"{effect} received a successful HTTP status with an unreadable response. "
            f"{check} before reporting success or repeating the service."
        )
    elif failure.invalid_json:
        message = (
            f"Home Assistant at {hass_url} answered with something other than JSON. Check that "
            f"{settings} points to Home Assistant."
        )
    elif status is None and effect is not None and failure.sent:
        message = (
            f"The connection to Home Assistant failed after {effect} was sent ({detail}), so it "
            f"may or may not have run. {check} before calling it again."
        )
    elif status is None:
        skipped = f"; {effect} was not called" if effect is not None else ""
        message = (
            f"Could not reach Home Assistant at {hass_url} ({detail}){_attempts(failure)}"
            f"{skipped}. Check that Home Assistant is running and that {settings} is right, "
            "then try again later."
        )
    elif effect is not None and status >= 500 and status not in _REFUSED_STATUSES:
        message = (
            f"Home Assistant failed while running {effect} (HTTP {status}: {detail}); it may "
            f"have partly run. {check} before calling it again."
        )
    elif status >= 500 or status in _REFUSED_STATUSES:
        message = (
            f"Home Assistant is busy or unavailable (HTTP {status}: {detail}){_attempts(failure)}. "
            "Try again later."
        )
    else:
        message = f"Home Assistant answered HTTP {status}: {detail}."
        if status == 404:
            message += f" Check that {settings} points to Home Assistant."
    return tool_failure(
        "home_assistant_error",
        message,
        retryable=failure.retryable,
        attempts_made=failure.attempts if failure.retryable and failure.attempts > 1 else None,
    )


def _unexpected(hass_url: str, path: str) -> JsonObject:
    return tool_failure(
        "home_assistant_error",
        f"Home Assistant at {hass_url} answered {path} in an unexpected format. Check that the "
        "server URL in Settings -> Integrations -> Extensions points to Home Assistant.",
        retryable=False,
    )


def _candidates_sentence(
    candidates: list[dict[str, Any]],
    repeat: Callable[[str], dict[str, Any]],
    tool: str,
    fallback: dict[str, Any],
) -> str:
    """Say which entities a failed reference may mean and how to continue."""
    if len(candidates) == 1:
        call = repeat(candidates[0]["entity_id"])
        return (
            f" Home Assistant has {candidate_text(candidates)}; if you mean it, call {tool} "
            f"{call_text(call)}."
        )
    if candidates:
        return (
            f" Entities that may match: {candidate_text(candidates)}. Repeat the call with the "
            "entity_id you mean."
        )
    return f" Find the id with ha_list_entities {call_text(fallback)}."


async def _entity_reference_failure(
    code: str,
    message: str,
    entity: str,
    repeat: Callable[[str], dict[str, Any]],
    tool: str,
    client: HomeAssistantClient,
) -> JsonObject:
    """Fail an unusable entity reference, naming the entities it may mean.

    ``repeat`` returns the corrected call for one candidate entity id.
    """
    domain, dot, object_id = entity.partition(".")
    if dot and not object_id.strip("."):
        fallback = {"domain": domain}
    else:
        fallback = {"area": (object_id.strip(".") or entity).replace("_", " ")}
    if _NAME_LIKE_RE.match(entity):
        candidates = entity_candidates(await client.all_states(), entity)
        message += _candidates_sentence(candidates, repeat, tool, fallback)
    else:
        message += " Find ids with ha_list_entities {}."
    return tool_failure(code, message, retryable=False)


def _repeat_call(arguments: JsonObject, entity: str) -> Callable[[str], dict[str, Any]]:
    """Return the call that repeats ``arguments`` with one entity id replaced."""
    ids = split_entity_ids(str(arguments.get("entity_id") or ""))

    def repeat(candidate: str) -> dict[str, Any]:
        replaced = [candidate if item == entity else item for item in ids] or [candidate]
        return {**arguments, "entity_id": ",".join(dict.fromkeys(replaced))}

    return repeat


# ---------------------------------------------------------------------------
# 1. ha_list_entities
# ---------------------------------------------------------------------------


def _no_match_note(entries: list[dict[str, Any]], domain: str, area: str) -> str:
    if not entries:
        return "Home Assistant has no entities."
    domains = sorted({entry["entity_id"].partition(".")[0] for entry in entries})
    if domain and domain not in domains:
        note = f'No entities in domain "{domain}". Domains with entities: {", ".join(domains)}.'
        if close := close_names(domain, domains):
            call = {"domain": close[0], **({"area": area} if area else {})}
            note += f" The closest is {close[0]}: {call_text(call)}."
        return note
    scope = [
        entry for entry in entries if not domain or entry["entity_id"].startswith(f"{domain}.")
    ]
    where = f"domain {domain}" if domain else "any domain"
    note = f'No entity name or id in {where} contains "{area}".'
    if words := area_suggestions(scope, area):
        call = {**({"domain": domain} if domain else {}), "area": words[0]}
        return note + f" Similar name words: {', '.join(words)}; try {call_text(call)}."
    listing = call_text({"domain": domain}) if domain else "{}"
    return note + f" List {'the domain' if domain else 'counts per domain'} with {listing}."


async def _handle_list_entities(
    context: ToolContext,
    arguments: JsonObject,
    client: HomeAssistantClient,
) -> JsonObject:
    domain = str(arguments.get("domain") or "")
    area = str(arguments.get("area") or "")
    after = str(arguments.get("after") or "")

    payload, failure = await client.request("GET", "/api/states")
    if failure is not None:
        return _failure_result(failure, client.url)
    entries = states(payload)
    if entries is None:
        return _unexpected(client.url, "/api/states")
    matched = [
        entry
        for entry in entries
        if (not domain or entry["entity_id"].startswith(f"{domain}."))
        and (not area or matches_area(entry, area))
    ]
    if not matched:
        return tool_success({"count": 0, "note": _no_match_note(entries, domain, area)})
    if (
        not context.programmatic
        and not domain
        and not area
        and not after
        and len(matched) > LINE_LIMIT
    ):
        content, note = domain_overview(matched)
        return tool_success({"count": len(matched), "note": note, "content": content})
    data: JsonObject = {"count": len(matched)}
    start = bisect_right(matched, after, key=lambda entry: entry["entity_id"]) if after else 0
    page = matched[start:] if context.programmatic else matched[start : start + LINE_LIMIT]
    if start + len(page) < len(matched):
        following: JsonObject = {
            key: arguments[key] for key in ("domain", "area") if key in arguments
        }
        following["after"] = page[-1]["entity_id"]
        data["note"] = (
            f"Showing {start + 1}-{start + len(page)} of {len(matched)} entities. "
            f"Continue with {HA_LIST_ENTITIES_NAME} {call_text(following)}."
        )
    elif not page:
        data["note"] = f"No matching entities after {after}."
    data["content"] = "\n".join(entity_line(entry) for entry in page)
    return tool_success(data)


# ---------------------------------------------------------------------------
# 2. ha_get_state
# ---------------------------------------------------------------------------


async def _handle_get_state(
    context: ToolContext,
    arguments: JsonObject,
    client: HomeAssistantClient,
) -> JsonObject:
    del context
    entity_id = str(arguments["entity_id"])
    if not ENTITY_ID_RE.match(entity_id):
        return await _entity_reference_failure(
            "invalid_arguments",
            f'ha_get_state was not run: "{entity_id}" is not an entity id; ids look like '
            "light.kitchen.",
            entity_id,
            _repeat_call(arguments, entity_id),
            HA_GET_STATE_NAME,
            client,
        )

    payload, failure = await client.request("GET", f"/api/states/{entity_id}")
    if failure is not None and failure.status == 404:
        return await _entity_reference_failure(
            "entity_not_found",
            f"Home Assistant has no entity {entity_id}.",
            entity_id,
            _repeat_call(arguments, entity_id),
            HA_GET_STATE_NAME,
            client,
        )
    if failure is not None:
        return _failure_result(failure, client.url)
    if not valid_state(payload, entity_id):
        return _unexpected(client.url, f"/api/states/{entity_id}")

    data: JsonObject = {
        "entity_id": entity_id,
        "state": payload["state"],
        "attributes": payload.get("attributes") or {},
        "last_changed": payload.get("last_changed"),
    }
    if payload.get("last_updated") != payload.get("last_changed"):
        data["last_updated"] = payload.get("last_updated")
    return tool_success(data)


# ---------------------------------------------------------------------------
# 3. ha_list_services
# ---------------------------------------------------------------------------


def _catalog(payload: Any) -> dict[str, dict[str, Any]] | None:
    if not isinstance(payload, list):
        return None
    catalog = {}
    for entry in payload:
        if not isinstance(entry, dict):
            return None
        domain, services = entry.get("domain"), entry.get("services")
        if not isinstance(domain, str) or not domain or not isinstance(services, dict):
            return None
        if not all(isinstance(definition, dict) for definition in services.values()):
            return None
        catalog[domain] = services
    return catalog


def _unknown_domain(domain: str, catalog: dict[str, dict[str, Any]], effect: str) -> JsonObject:
    message = f"Home Assistant has no domain {domain}{effect}."
    if close := close_names(domain, list(catalog)):
        message += (
            f" Close domains: {', '.join(close)}; list one with ha_list_services "
            f"{call_text({'domain': close[0]})}."
        )
    else:
        message += " List all domains with ha_list_services {}."
    return tool_failure("service_not_found", message, retryable=False)


def _unknown_service(
    domain: str,
    service: str,
    services: dict[str, Any],
    effect: str,
    repeat: tuple[str, dict[str, Any]],
) -> JsonObject:
    message = (
        f"Home Assistant has no service {domain}.{service}{effect}. Services of {domain}: "
        f"{', '.join(sorted(services))}."
    )
    if close := close_names(service, list(services)):
        tool, call = repeat
        corrected = {**call, "service": close[0]}
        message += f" If you mean {close[0]}, call {tool} {call_text(corrected)}."
    return tool_failure("service_not_found", message, retryable=False)


async def _handle_list_services(
    context: ToolContext,
    arguments: JsonObject,
    client: HomeAssistantClient,
) -> JsonObject:
    domain = str(arguments.get("domain") or "")
    service = str(arguments.get("service") or "")

    payload, failure = await client.request("GET", "/api/services")
    if failure is not None:
        return _failure_result(failure, client.url)
    catalog = _catalog(payload)
    if catalog is None:
        return _unexpected(client.url, "/api/services")
    if not domain:
        lines = [
            f"{name}: "
            + ("blocked in vBot" if name in _BLOCKED_DOMAINS else ", ".join(sorted(services)))
            for name, services in sorted(catalog.items())
        ]
        return tool_success({"count": len(catalog), "content": "\n".join(lines)})
    services = catalog.get(domain)
    if services is None:
        return _unknown_domain(domain, catalog, "")
    data: JsonObject = {}
    if domain in _BLOCKED_DOMAINS:
        data["note"] = f"vBot blocks calls to {domain} services."
    if service:
        definition = services.get(service)
        if not isinstance(definition, dict):
            return _unknown_service(
                domain, service, services, "", (HA_LIST_SERVICES_NAME, {"domain": domain})
            )
        return tool_success(
            {
                "count": 1,
                **data,
                "content": service_detail(domain, service, definition, full=context.programmatic),
            }
        )
    lines = [
        service_detail(domain, name, definition, full=True)
        if context.programmatic
        else service_line(name, definition)
        for name, definition in sorted(services.items())
        if isinstance(definition, dict)
    ]
    return tool_success({"count": len(lines), **data, "content": "\n".join(lines)})


# ---------------------------------------------------------------------------
# 4. ha_call_service
# ---------------------------------------------------------------------------


def _check_call(entities: list[str]) -> str:
    if len(entities) == 1:
        return f"Check with {HA_GET_STATE_NAME} {call_text({'entity_id': entities[0]})}"
    if entities:
        return f"Check with {HA_GET_STATE_NAME} for each named entity"
    return "Check the intended effect at its destination"


async def _rejected_call(
    arguments: JsonObject,
    failure: _Failure,
    client: HomeAssistantClient,
) -> JsonObject:
    """Explain a service call Home Assistant refused as a bad request."""
    domain, service = str(arguments["domain"]), str(arguments["service"])
    effect = f"{domain}.{service}"
    payload, services_failure = await client.request("GET", "/api/services")
    catalog = (_catalog(payload) or {}) if services_failure is None else {}
    if catalog and domain not in catalog:
        return _unknown_domain(domain, catalog, f", so {effect} was not called")
    services = catalog.get(domain) or {}
    if catalog and service not in services:
        return _unknown_service(
            domain,
            service,
            services,
            f", so {effect} was not called",
            (HA_CALL_SERVICE_NAME, dict(arguments)),
        )
    fields = call_text({"domain": domain, "service": service})
    return tool_failure(
        "home_assistant_error",
        f"Home Assistant rejected {effect} (HTTP {failure.status}: {failure.detail}). Check its "
        f"fields with {HA_LIST_SERVICES_NAME} {fields}.",
        retryable=False,
    )


def _response_fields(response: Any) -> JsonObject:
    text = call_text(response)
    if len(text) <= _RESPONSE_CHARACTERS:
        return {"response": response}
    return {
        "response": text[:_RESPONSE_CHARACTERS],
        "response_note": f"The response was cut at {_RESPONSE_CHARACTERS} characters.",
    }


def _state_read_failure(failure: _Failure) -> str:
    if failure.status is not None:
        return f"state read failed (HTTP {failure.status}: {failure.detail})"
    if failure.invalid_json:
        return "state read returned invalid JSON"
    if failure.timed_out:
        return "state read timed out"
    return "state read failed because of a connection problem"


async def _handle_call_service(
    context: ToolContext,
    arguments: JsonObject,
    client: HomeAssistantClient,
) -> JsonObject:
    del context
    domain, service = str(arguments["domain"]), str(arguments["service"])
    effect = f"{domain}.{service}"
    entity_text = str(arguments.get("entity_id") or "")
    entities = split_entity_ids(entity_text)
    data = dict(arguments.get("data") or {})

    if domain in _BLOCKED_DOMAINS:
        return tool_failure(
            "blocked_domain",
            f"vBot blocks the Home Assistant domain {domain} because its services can run "
            f"commands or send requests from the server; {effect} was not called. Tell the user "
            "if they need it.",
            retryable=False,
        )
    for entity in entities:
        if not ENTITY_ID_RE.match(entity):
            return await _entity_reference_failure(
                "invalid_arguments",
                f'ha_call_service was not run: "{entity}" is not an entity id; ids look like '
                "light.kitchen.",
                entity,
                _repeat_call(arguments, entity),
                HA_CALL_SERVICE_NAME,
                client,
            )

    body = dict(data)
    if entities:
        body["entity_id"] = entities[0] if len(entities) == 1 else entities
    payload, failure, response_problem = await client.post_service(
        f"/api/services/{domain}/{service}",
        body,
        bool(arguments.get("return_response")),
    )
    if response_problem == "unsupported":
        return tool_failure(
            "invalid_arguments",
            f"{effect} returns no data, so Home Assistant refused return_response and did not "
            "run it. Call it again without return_response.",
            retryable=False,
        )
    if failure is not None and failure.status in (400, 404):
        return await _rejected_call(arguments, failure, client)
    if failure is not None:
        return _failure_result(failure, client.url, effect=effect, check=_check_call(entities))

    response_fields = {}
    if isinstance(payload, dict):
        if "service_response" in payload:
            response_fields = _response_fields(payload["service_response"])
        payload = payload.get("changed_states")
    reported = states(payload)
    if reported is None:
        return tool_failure(
            "home_assistant_error",
            f"{effect} received a successful HTTP status, but the response did not contain "
            f"valid entity states. {_check_call(entities)} before reporting success "
            "or repeating the service.",
            retryable=False,
        )
    # State order within each entity is stable, so the final entry is the latest one.
    changed = list({entry["entity_id"]: entry for entry in reported}.values())
    changed_ids = {entry["entity_id"] for entry in changed}
    attributes = tuple(key for key in data if isinstance(key, str))
    # Entities that answered with values from before the call: accepted, not reported yet.
    pending: dict[str, list[str]] = {}

    def observed_line(entry: dict[str, Any], *, unchanged: bool) -> str:
        line = entity_line(entry, attributes)
        fields = [] if entry["state"] in _UNKNOWN_STATES else unreported_fields(entry, data)
        if fields:
            pending[entry["entity_id"]] = fields
            return f"{line} [requested {', '.join(fields)} not reported yet]"
        return f"{line} [unchanged]" if unchanged else line

    lines = [observed_line(entry, unchanged=False) for entry in changed]
    observed = list(changed)
    missing: list[str] = []
    unchecked = [entity for entity in entities if entity not in changed_ids]
    unverified: dict[str, str] = {}
    for entity in unchecked[:_TARGET_CHECK_LIMIT]:
        current, check_failure = await client.request("GET", f"/api/states/{entity}")
        if check_failure is not None:
            if check_failure.status == 404:
                missing.append(entity)
            else:
                unverified[entity] = _state_read_failure(check_failure)
        elif valid_state(current, entity):
            observed.append(current)
            lines.append(observed_line(current, unchanged=True))
        else:
            unverified[entity] = "state read returned no valid entity state"
    for entity in unchecked[_TARGET_CHECK_LIMIT:]:
        unverified[entity] = (
            f"state not checked: the {_TARGET_CHECK_LIMIT}-target readback limit was reached"
        )

    if (
        missing
        and len(missing) == len(entities)
        and not changed
        and not response_fields
        and response_problem is None
        and not data.keys() & TARGET_FIELDS
    ):
        return await _entity_reference_failure(
            "entity_not_found",
            f"Home Assistant accepted {effect} and reported no state changes. "
            f"Could not find {', '.join(missing)} after the call.",
            missing[0],
            lambda candidate: {"entity_id": candidate},
            HA_GET_STATE_NAME,
            client,
        )
    result: JsonObject = {"service": effect, "changed": len(changed)}
    if missing:
        listing = call_text({"domain": missing[0].partition(".")[0]})
        result["note"] = (
            f"Could not find {', '.join(missing)} after {effect}. "
            f"Find the id with {HA_LIST_ENTITIES_NAME} {listing}."
        )
    elif not changed and not unverified and not pending:
        result["note"] = "Home Assistant reported no entity state changes."
    for entry in observed:
        if entry.get("state") in _UNKNOWN_STATES:
            unverified[entry["entity_id"]] = f"state is {entry['state']}"
    if unverified or pending:
        result["unconfirmed"] = [*unverified, *pending]
    if unverified:
        lines.extend(f"{entity}: [unconfirmed: {reason}]" for entity, reason in unverified.items())
        note = (
            f"Home Assistant accepted {effect}, but the requested outcome is not confirmed "
            f"for {', '.join(unverified)}. "
            f"{_check_call(list(unverified))} before reporting success or "
            "repeating the service."
        )
        result["note"] = f"{result['note']} {note}" if missing else note
    if pending:
        fields = ", ".join(dict.fromkeys(field for names in pending.values() for field in names))
        note = (
            f"Home Assistant accepted {effect}, but {', '.join(pending)} still reports other "
            f"values than requested for {fields}. Many devices report a new value only at their "
            "next poll, so this does not mean that the call failed. Do not repeat it: tell the "
            "user what was sent and that the device has not confirmed it yet."
        )
        result["note"] = f"{result['note']} {note}" if "note" in result else note
    result.update(response_fields)
    if response_problem == "missing":
        result["response_note"] = (
            f"Home Assistant accepted {effect} but omitted the requested service response. "
            f"{_check_call(entities)} before repeating the service."
        )
    if lines:
        result["content"] = "\n".join(lines)
    return tool_success(result)


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

_HASS_TOKEN_ENV_KEY = "HASS_TOKEN"
_URL_CONFIG_KEY = "url"

# Shown by tool.list for the four not-ready HA tools until the token is set.
# Server-delivered English text (plain ASCII), like a tool description — not i18n.
_HASS_READINESS_HINT = (
    "Requires a Home Assistant connection - set the server URL and token "
    "in Settings -> Integrations -> Extensions."
)


def _resolve_token(api: Any) -> str:
    """Resolve the HA token live (process env, then the Secret Store)."""
    return str(api.resolve_credential(_HASS_TOKEN_ENV_KEY)).strip()


def _resolve_url(api: Any) -> str:
    """Resolve the HA server URL live from extension config, default otherwise.

    The trailing slash is stripped because the URL is user-typed in the settings
    form; the endpoint paths are always joined with a leading ``/``.
    """
    configured = str(api.get_config().get(_URL_CONFIG_KEY) or "").strip()
    return (configured or _DEFAULT_HASS_URL).rstrip("/")


def _missing_token_failure() -> JsonObject:
    """Defense-in-depth failure for an empty token at call time."""
    return tool_failure(
        "home_assistant_error",
        "Home Assistant is not connected: no access token is set. Tell the user to set it in "
        "Settings -> Integrations -> Extensions.",
        retryable=False,
    )


def register(api: Any) -> None:
    """Register the Home Assistant tools and their settings schema.

    All four tools are always registered; a shared readiness predicate on the
    token keeps them out of the model-facing surfaces until it is set. Token and
    URL are resolved live on every call so a settings change applies without a
    restart.
    """
    api.register_settings(
        [
            {
                "key": "url",
                "type": "text",
                "label": "Server URL",
                "description": "Base URL of your Home Assistant instance.",
                "default": _DEFAULT_HASS_URL,
            },
            {
                "key": "token",
                "type": "secret",
                "label": "Access token",
                "description": "Home Assistant long-lived access token.",
                "env_key": _HASS_TOKEN_ENV_KEY,
            },
            {
                "key": "wakeword_use_decision",
                "type": "toggle",
                "label": "Recognize rephrased wakeword commands",
                "description": (
                    "Use the configured Decision Model when speech differs from a saved "
                    "phrase or alias. Exact matches work even without a Decision Model."
                ),
                "default": True,
            },
            {
                "key": "wakeword_notify_agent",
                "type": "toggle",
                "label": "Inform the Agent about wakeword commands",
                "description": (
                    "Send the wakeword target a System Reminder with the Tool call and its result."
                ),
                "default": False,
            },
        ]
    )
    WakewordCommands(api).register()

    def _is_ready() -> bool:
        return bool(api.resolve_credential(_HASS_TOKEN_ENV_KEY).strip())

    async def list_entities_handler(
        context: ToolContext,
        arguments: JsonObject,
    ) -> JsonObject:
        token = _resolve_token(api)
        if not token:
            return _missing_token_failure()
        return await _handle_list_entities(
            context, arguments, HomeAssistantClient(_resolve_url(api), token, api.logger)
        )

    async def get_state_handler(
        context: ToolContext,
        arguments: JsonObject,
    ) -> JsonObject:
        token = _resolve_token(api)
        if not token:
            return _missing_token_failure()
        return await _handle_get_state(
            context, arguments, HomeAssistantClient(_resolve_url(api), token, api.logger)
        )

    async def list_services_handler(
        context: ToolContext,
        arguments: JsonObject,
    ) -> JsonObject:
        token = _resolve_token(api)
        if not token:
            return _missing_token_failure()
        return await _handle_list_services(
            context, arguments, HomeAssistantClient(_resolve_url(api), token, api.logger)
        )

    async def call_service_handler(
        context: ToolContext,
        arguments: JsonObject,
    ) -> JsonObject:
        token = _resolve_token(api)
        if not token:
            return _missing_token_failure()
        return await _handle_call_service(
            context, arguments, HomeAssistantClient(_resolve_url(api), token, api.logger)
        )

    api.register_tool_family(HA_TOOL_FAMILY, "Home Assistant")

    api.register_tool(
        HA_LIST_ENTITIES_NAME,
        HA_LIST_ENTITIES_DESCRIPTION,
        HA_LIST_ENTITIES_PARAMETERS,
        list_entities_handler,
        unadvertised_parameters={"after": {"type": "string"}},
        summary="List Home Assistant entities.",
        argument_normalizer=list_entities_normalizer(
            HA_LIST_ENTITIES_NAME, HA_LIST_ENTITIES_PARAMETERS
        ),
        result_schema={"type": "object", "required": ["count"]},
        parallel_safe=True,
        open_input_schema=True,
        ready=_is_ready,
        readiness_hint=_HASS_READINESS_HINT,
        family=HA_TOOL_FAMILY,
    )
    api.register_tool(
        HA_GET_STATE_NAME,
        HA_GET_STATE_DESCRIPTION,
        HA_GET_STATE_PARAMETERS,
        get_state_handler,
        summary="Get one Home Assistant entity's state.",
        argument_normalizer=get_state_normalizer(HA_GET_STATE_NAME, HA_GET_STATE_PARAMETERS),
        result_schema={"type": "object", "required": ["entity_id", "state"]},
        display=ToolDisplay(summary_fields=("entity_id",)),
        parallel_safe=True,
        open_input_schema=True,
        ready=_is_ready,
        readiness_hint=_HASS_READINESS_HINT,
        family=HA_TOOL_FAMILY,
    )
    api.register_tool(
        HA_LIST_SERVICES_NAME,
        HA_LIST_SERVICES_DESCRIPTION,
        HA_LIST_SERVICES_PARAMETERS,
        list_services_handler,
        summary="List Home Assistant services.",
        argument_normalizer=list_services_normalizer(
            HA_LIST_SERVICES_NAME, HA_LIST_SERVICES_PARAMETERS
        ),
        result_schema={"type": "object", "required": ["count"]},
        parallel_safe=True,
        open_input_schema=True,
        unadvertised_parameters=_LIST_SERVICES_UNADVERTISED,
        ready=_is_ready,
        readiness_hint=_HASS_READINESS_HINT,
        family=HA_TOOL_FAMILY,
    )
    api.register_tool(
        HA_CALL_SERVICE_NAME,
        HA_CALL_SERVICE_DESCRIPTION,
        HA_CALL_SERVICE_PARAMETERS,
        call_service_handler,
        summary="Control Home Assistant devices.",
        argument_normalizer=call_service_normalizer(
            HA_CALL_SERVICE_NAME, HA_CALL_SERVICE_PARAMETERS
        ),
        result_schema={"type": "object", "required": ["service", "changed"]},
        display=ToolDisplay(summary_fields=("domain", "service", "entity_id")),
        open_input_schema=True,
        unadvertised_parameters=_CALL_SERVICE_UNADVERTISED,
        ready=_is_ready,
        readiness_hint=_HASS_READINESS_HINT,
        family=HA_TOOL_FAMILY,
    )

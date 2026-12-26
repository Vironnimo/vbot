"""Select a wire protocol, evaluate policy layers and freeze one resolved profile."""

from __future__ import annotations

import functools
from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, cast

from core.providers._wire_profile_files import (
    PROFILE_SCHEMA,
    RuleMatcher,
    WireIssueReport,
    WireModelEntry,
    WireProfileFile,
    WireRule,
    child_node,
    is_opaque,
)
from core.providers._wire_protocol_defaults import PROTOCOL_DEFAULTS
from core.providers.reasoning import normalize_thinking_effort
from core.providers.reasoning_dialects import dialect_carriers
from core.providers.wire_observations import (
    EXCLUSIVE_GROUP_SEPARATOR,
    ObservedFacts,
)
from core.providers.wire_profile import (
    Admission,
    BudgetRule,
    DecisionWire,
    MediaRules,
    ParameterRule,
    ProfileStatus,
    Protocol,
    ReasoningWire,
    ReplayRules,
    RequestRules,
    ResponseRules,
    Verification,
    WireProfile,
    thaw_json,
)

if TYPE_CHECKING:
    from core.models.models import Model

LAYER_PROTOCOL = "protocol"
LAYER_FILE_DEFAULTS = "defaults"
LAYER_FILE_PROTOCOL = "protocols"
LAYER_FILE_CONNECTION = "connections"
LAYER_FAMILY_DEFAULT = "family_default"
LAYER_CATALOG = "catalog"
LAYER_CATALOG_HINT = "catalog_hint"
LAYER_RULE = "rule"
LAYER_OBSERVED = "observed"
LAYER_MODEL = "model"
LAYER_MODEL_CONNECTION = "model_connection"
_GENERIC_LAYERS = frozenset(
    {LAYER_PROTOCOL, LAYER_FILE_DEFAULTS, LAYER_FILE_PROTOCOL, LAYER_FILE_CONNECTION}
)

_CATALOG_HINT_PROTOCOLS: Mapping[str, Protocol] = MappingProxyType(
    {
        "@ai-sdk/anthropic": "messages",
        "@ai-sdk/google": "gemini",
        "@ai-sdk/openai": "responses",
        "@ai-sdk/openai-compatible": "chat_completions",
    }
)
"""Catalog protocol hint (``metadata.<provider>.npm``, the Model's own AI SDK
package) → the wire protocol that package speaks. Any other package names no
protocol vBot can derive and is ignored."""


# Structured reasoning carriers: opaque state that replay fidelity decides, never readable text.
_STRUCTURED_REASONING_FIELDS = frozenset({"reasoning_details", "encrypted_content"})


class Resolution:
    def __init__(
        self,
        *,
        provider_id: str,
        connection_id: str,
        model_id: str,
        model: Model | None,
        file: WireProfileFile | None,
        protocols: Sequence[Protocol] | None,
        observed: ObservedFacts | None,
        report: WireIssueReport,
    ) -> None:
        self.provider_id = provider_id
        self.connection_id = connection_id
        self.model_id = model_id
        self.model = model
        self.file = file
        self.protocols = tuple(protocols) if protocols else ("chat_completions",)
        self.observed = observed
        self.report = report
        self.entry = file.models.get(model_id) if file is not None else None
        self.rules = self._matching_rules(file.rules) if file is not None else ()
        self.values: dict[str, Any] = {}
        self.provenance: dict[str, str] = {}

    def resolve(self) -> WireProfile:
        file = self.file
        entry = self.entry
        rules = self.rules
        family_defaults = self._matching_rules(file.family_defaults) if file is not None else ()
        protocol, protocol_layer = self._protocol(entry, rules, family_defaults)
        self.provenance["protocol"] = protocol_layer

        self._apply(PROTOCOL_DEFAULTS[protocol], LAYER_PROTOCOL)
        if file is not None:
            self._apply(file.defaults, LAYER_FILE_DEFAULTS)
            self._apply(file.protocols.get(protocol, _EMPTY), LAYER_FILE_PROTOCOL)
            self._apply(file.connections.get(self.connection_id, _EMPTY), LAYER_FILE_CONNECTION)
        for rule in family_defaults:
            if rule.values.get("protocol", protocol) == protocol:
                self._apply(rule.values, f"{LAYER_FAMILY_DEFAULT}[{rule.index}]")
        self._apply_catalog(protocol)
        for rule in rules:
            self._apply(rule.values, f"{LAYER_RULE}[{rule.index}]")
        if self.observed is not None and not self.observed.is_empty():
            self._apply_observed(self.observed)
        if entry is not None:
            self._apply(entry.values, LAYER_MODEL)
            self._apply(entry.connections.get(self.connection_id, _EMPTY), LAYER_MODEL_CONNECTION)
        self._bound_media_types()
        if self.observed is not None and self.observed.max_output_tokens is not None:
            self._bound_output_limit(self.observed.max_output_tokens)
        if self.observed is not None and self.observed.request_max_images is not None:
            media = self.values.setdefault("media", {})
            configured = media.get("request_max_images")
            if configured is None or self.observed.request_max_images < configured:
                media["request_max_images"] = self.observed.request_max_images
                self.provenance["media.request_max_images"] = LAYER_OBSERVED

        status, verification = self.status()
        sampling = _catalog_hint(self.provider_id, self.model, "sampling")
        return WireProfile(
            provider_id=self.provider_id,
            connection_id=self.connection_id,
            model_id=self.model_id,
            protocol=protocol,
            status=status,
            verification=verification,
            admission=_build_admission(self.values.get("admission", {})),
            request=_build_request(self.values.get("request", {})),
            reasoning=_build_reasoning(self.values.get("reasoning", {})),
            response=_build_response(self.values.get("response", {})),
            replay=_build_replay(self.values.get("replay", {})),
            media=_build_media(self.values.get("media", {})),
            decision=_build_decision(self.values.get("decision", {})),
            known_model=self.model is not None,
            catalog_sampling=_frozen(sampling) if isinstance(sampling, Mapping) else _EMPTY,
            provenance=_frozen_provenance(tuple(self.provenance.items())),
        )

    # -- protocol -------------------------------------------------------------

    def _protocol(
        self,
        entry: WireModelEntry | None,
        rules: Sequence[WireRule],
        family_defaults: Sequence[WireRule],
    ) -> tuple[Protocol, str]:
        candidates: list[tuple[Any, str]] = []
        if entry is not None:
            candidates.append(
                (
                    entry.connections.get(self.connection_id, _EMPTY).get("protocol"),
                    LAYER_MODEL_CONNECTION,
                )
            )
            candidates.append((entry.values.get("protocol"), LAYER_MODEL))
        for rule in reversed(rules):
            candidates.append((rule.values.get("protocol"), f"{LAYER_RULE}[{rule.index}]"))
        hinted = self._hinted_protocol()
        if hinted is not None:
            candidates.append((hinted, LAYER_CATALOG_HINT))
        for rule in reversed(family_defaults):
            candidates.append(
                (rule.values.get("protocol"), f"{LAYER_FAMILY_DEFAULT}[{rule.index}]")
            )
        if self.file is not None:
            candidates.append(
                (
                    self.file.connections.get(self.connection_id, _EMPTY).get("protocol"),
                    LAYER_FILE_CONNECTION,
                )
            )
            candidates.append((self.file.defaults.get("protocol"), LAYER_FILE_DEFAULTS))
        for value, layer in candidates:
            if value is None:
                continue
            if value in self.protocols:
                return cast(Protocol, value), layer
            self.report(
                f"wire profile {self.provider_id}:{self.connection_id}/{self.model_id}: "
                f"protocol {value!r} from {layer} is not spoken by the Provider's Adapter "
                f"({', '.join(self.protocols)}), ignoring it"
            )
        return self.protocols[0], LAYER_PROTOCOL

    def _bound_media_types(self) -> None:
        """Only offer formats the selected wire can carry and the Model can read."""
        reported = _catalog_hint(self.provider_id, self.model, "reported_modalities")
        inputs = reported.get("input_modalities") if isinstance(reported, Mapping) else None
        if not isinstance(inputs, (list, tuple)):
            return
        accepted = {item for item in inputs if isinstance(item, str)}
        if "pdf" in accepted:
            accepted.add("application/pdf")
        media = self.values.get("media", {})
        types = media.get("types", ())
        families = accepted & {"audio", "image", "video"}
        allowed = tuple(
            mime for mime in types if mime in accepted or mime.partition("/")[0] in families
        )
        if len(allowed) < len(types):
            media["types"] = allowed
            self.provenance["media.types"] = LAYER_CATALOG

    def _hinted_protocol(self) -> Protocol | None:
        """The catalog's declared wire, with the per-Model SDK package as fallback.

        A hint is a catalog fact, not a curated choice: a package the Adapter
        cannot speak is skipped silently instead of reported as a data issue.
        """

        declared = _catalog_hint(self.provider_id, self.model, "catalog_protocol")
        if isinstance(declared, str) and declared in self.protocols:
            return cast(Protocol, declared)
        npm = _catalog_hint(self.provider_id, self.model, "npm")
        protocol = _CATALOG_HINT_PROTOCOLS.get(npm) if isinstance(npm, str) else None
        return protocol if protocol in self.protocols else None

    # -- rules ----------------------------------------------------------------

    def _matching_rules(self, rules: Sequence[WireRule]) -> tuple[WireRule, ...]:
        return tuple(rule for rule in rules if self._matches(rule.when))

    def _matches(self, when: RuleMatcher) -> bool:
        model = self.model
        model_id = self.model_id
        if when.connections is not None and self.connection_id not in when.connections:
            return False
        if when.ids is not None and model_id not in when.ids:
            return False
        if when.prefix is not None and not model_id.startswith(when.prefix):
            return False
        if when.suffix is not None and not model_id.endswith(when.suffix):
            return False
        if when.unknown is not None and when.unknown != (model is None):
            return False
        if when.family is not None and (model is None or model.family not in when.family):
            return False
        if when.control is not None:
            control = model.capabilities.reasoning.control if model is not None else None
            if (control or "none") not in when.control:
                return False
        if when.npm is not None and _catalog_hint(self.provider_id, model, "npm") not in when.npm:
            return False
        return not when.metadata or self._metadata_matches(when.metadata)

    def _metadata_matches(self, expected: Mapping[str, Any]) -> bool:
        facts = _provider_metadata(self.provider_id, self.model)
        for key, wanted in expected.items():
            actual = facts.get(key)
            if isinstance(wanted, Mapping) and set(wanted) == {"contains"}:
                if not isinstance(actual, list | tuple) or wanted["contains"] not in actual:
                    return False
            elif thaw_json(actual) != thaw_json(wanted):
                return False
        return True

    # -- layers ---------------------------------------------------------------

    def _apply(self, partial: Mapping[str, Any], layer: str) -> None:
        # The protocol was decided first (``_protocol``); layers only shape fields.
        fields = {key: value for key, value in partial.items() if key != "protocol"}
        _merge_into(self.values, fields, PROFILE_SCHEMA, "", layer, self.provenance)

    def _apply_catalog(self, protocol: Protocol) -> None:
        model = self.model
        if model is None:
            return
        reasoning = model.capabilities.reasoning
        partial: dict[str, Any] = {}
        reasoning_values: dict[str, Any] = {}
        if isinstance(reasoning.supported, bool):
            reasoning_values["supported"] = reasoning.supported
        if isinstance(reasoning.control, str):
            reasoning_values["control"] = reasoning.control
        levels = tuple(
            level for raw in reasoning.levels or () if (level := normalize_thinking_effort(raw))
        )
        if levels:
            reasoning_values["catalog_levels"] = levels
        budget_max = reasoning.budget_max
        if isinstance(budget_max, int) and not isinstance(budget_max, bool) and budget_max > 0:
            reasoning_values["budget_max"] = budget_max
        if reasoning.mandatory or self.provenance.get("reasoning.mandatory", "").startswith(
            f"{LAYER_FAMILY_DEFAULT}["
        ):
            reasoning_values["mandatory"] = reasoning.mandatory
        if reasoning_values:
            partial["reasoning"] = reasoning_values

        request: dict[str, Any] = {}
        input_limit = _catalog_hint(self.provider_id, model, "max_input_tokens")
        if type(input_limit) is int and input_limit > 0:
            request["input_token_limit"] = input_limit
        structured = _catalog_hint(self.provider_id, model, "structured_output")
        dropped = []
        if isinstance(structured, bool):
            request["options"] = {"structured_outputs": structured}
            if not structured:
                dropped.append("response_format")
        if not model.capabilities.tools and (
            _catalog_hint(self.provider_id, model, "catalog_protocol")
            or _catalog_hint(self.provider_id, model, "tool_calls") is False
        ):
            dropped.extend(("tools", "tool_choice", "parallel_tool_calls"))
        sampling = _catalog_hint(self.provider_id, model, "sampling")
        if isinstance(sampling, Mapping):
            dropped.extend(key for key, supported in sampling.items() if supported is False)
            allowed = self.values.get("request", {}).get("allowed_parameters")
            if protocol == "responses" and allowed is not None:
                # Only parameters the Responses codec can actually render.
                extra = [key for key in ("temperature", "top_p") if sampling.get(key) is True]
                request["allowed_parameters"] = tuple(dict.fromkeys([*allowed, *extra]))
        if dropped:
            request["parameters"] = {key: {"mode": "drop"} for key in dropped}
        if request:
            partial["request"] = request

        current_fields = tuple(self.values.get("response", {}).get("reasoning_fields", ()))
        # models.dev ``interleaved.field`` (an OpenAI-compatible Chat setting):
        # the Model answers with readable reasoning in this field and takes it
        # back there in history. A structured carrier is opaque state, which
        # replay fidelity decides, never a readable field.
        interleaved = _catalog_hint(self.provider_id, model, "interleaved_field")
        if (
            protocol == "chat_completions"
            and isinstance(interleaved, str)
            and interleaved
            and interleaved not in _STRUCTURED_REASONING_FIELDS
        ):
            partial["response"] = {
                "reasoning_fields": (interleaved, *(f for f in current_fields if f != interleaved))
            }
            partial["replay"] = {"history_field": interleaved}
        _merge_into(self.values, partial, _CATALOG_SCHEMA, "", LAYER_CATALOG, self.provenance)

    def _apply_observed(self, facts: ObservedFacts) -> None:
        """Translate learned facts into profile values (below every Model entry)."""

        partial: dict[str, Any] = {}
        field = facts.reasoning_field
        if field:
            current = tuple(self.values.get("response", {}).get("reasoning_fields", ()))
            partial["response"] = {
                "reasoning_fields": (field, *(item for item in current if item != field))
            }
            # Echo the observed field back only where the wire opts in and the
            # carrier is a generic default; catalog hints and rules know better.
            replay = self.values.get("replay", {})
            history_source = self.provenance.get("replay.history_field", "")
            if (
                replay.get("echo_response_field") is True
                and replay.get("history_field") is not None
                and (
                    history_source in _GENERIC_LAYERS
                    or history_source.startswith(f"{LAYER_FAMILY_DEFAULT}[")
                )
            ):
                partial["replay"] = {"history_field": field}
        if facts.reasoning_returned and self.values.get("reasoning", {}).get("supported") is None:
            # A Model the catalog does not know returned reasoning: it reasons.
            partial["reasoning"] = {"supported": True}
        if facts.rejected_parameters:
            partial["request"] = {
                "parameters": {name: {"mode": "drop"} for name in facts.rejected_parameters}
            }
        if facts.exclusive_parameters:
            # Learned groups join the configured ones instead of replacing them.
            configured = tuple(self.values.get("request", {}).get("exclusive_parameters", ()))
            learned = tuple(
                tuple(name.split(EXCLUSIVE_GROUP_SEPARATOR)) for name in facts.exclusive_parameters
            )
            partial.setdefault("request", {})["exclusive_parameters"] = tuple(
                dict.fromkeys((*(tuple(group) for group in configured), *learned))
            )
        rejected = facts.rejected_efforts
        narrowed_map: dict[str, str] | None = None
        if rejected:
            reasoning = _build_reasoning(self.values.get("reasoning", {}))
            learned = partial.setdefault("reasoning", {})
            if "none" in rejected and (
                "none" not in reasoning.ladder or dialect_carriers(reasoning.dialect).off_switch
            ):
                # A rejected explicit off that no ladder rung spells (the
                # dialect's off switch, or a ``none`` outside the ladder):
                # Agent effort ``none`` leaves reasoning to the Provider.
                learned["off"] = "omit"
            if any(level in rejected for level in reasoning.ladder) or any(
                level in rejected for level in reasoning.effort_map.values()
            ):
                narrowed_map = {
                    effort: level
                    for effort, level in reasoning.effort_map.items()
                    if level not in rejected
                }
                learned["levels"] = tuple(
                    level for level in reasoning.ladder if level not in rejected
                )
                learned["effort_map"] = narrowed_map
        if facts.off_ignored:
            # The Model reasons anyway when the request turns reasoning off, and
            # an ignored off can leak that reasoning into the answer: Agent
            # effort ``none`` asks for the lowest level instead.
            partial.setdefault("reasoning", {})["off"] = "lowest"
        if facts.effort_updates_rejected:
            partial.setdefault("reasoning", {})["effort_updates"] = False
        _merge_into(self.values, partial, PROFILE_SCHEMA, "", LAYER_OBSERVED, self.provenance)
        if narrowed_map is not None:
            # A rejected mapping must disappear, not merge with the earlier map.
            self.values["reasoning"]["effort_map"] = narrowed_map

    def _bound_output_limit(self, stated: int) -> None:
        """Bound the output cap of every layer by the maximum the Provider stated.

        Applied after the Model entry: no configured value can make the wire
        accept more, and a configured cap below the stated maximum stays.
        """

        request = self.values.setdefault("request", {})
        configured = request.get("output_limit_cap")
        if configured is None or stated < configured:
            request["output_limit_cap"] = stated
            self.provenance["request.output_limit_cap"] = LAYER_OBSERVED

    # -- status ---------------------------------------------------------------

    def status(self) -> tuple[ProfileStatus, Verification | None]:
        """Judge the matched rules and Model entry without applying the profile layers."""
        entry = self.entry
        if entry is not None:
            verification = entry.verification
            if verification is not None and (
                not verification.connections or self.connection_id in verification.connections
            ):
                return "verified", verification
            return "configured", None
        if any(rule.when.ids is not None for rule in self.rules):
            return "configured", None
        return "inferred", None


_EMPTY: Mapping[str, Any] = MappingProxyType({})

# The catalog layer also writes ``reasoning.catalog_levels``, which no file may set.
_CATALOG_SCHEMA: dict[str, Any] = {
    **PROFILE_SCHEMA,
    "reasoning": {
        **PROFILE_SCHEMA["reasoning"],
        "catalog_levels": PROFILE_SCHEMA["reasoning"]["floor"],
    },
}


def _merge_into(
    target: dict[str, Any],
    partial: Mapping[str, Any],
    schema: Any,
    prefix: str,
    layer: str,
    provenance: dict[str, str],
) -> None:
    for key, value in partial.items():
        node = child_node(schema, key)
        path = f"{prefix}{key}"
        if node is None or is_opaque(node):
            target[key] = value
            provenance[path] = layer
            continue
        child = target.get(key)
        if not isinstance(child, dict):
            child = {}
            target[key] = child
        _merge_into(child, value, node, f"{path}.", layer, provenance)


def _provider_metadata(provider_id: str, model: Model | None) -> Mapping[str, Any]:
    if model is None:
        return _EMPTY
    facts = model.metadata.get(provider_id.replace("-", "_"))
    return facts if isinstance(facts, Mapping) else _EMPTY


def _catalog_hint(provider_id: str, model: Model | None, key: str) -> Any:
    return _provider_metadata(provider_id, model).get(key)


# ---------------------------------------------------------------------------
# Building the frozen profile
# ---------------------------------------------------------------------------


def _frozen(mapping: Mapping[str, Any] | None) -> Mapping[str, Any]:
    return MappingProxyType(dict(mapping)) if mapping else _EMPTY


@functools.lru_cache(maxsize=16)
def _frozen_provenance(fields: tuple[tuple[str, str], ...]) -> Mapping[str, str]:
    """Share ordered field origins without retaining profiles or their values."""
    return MappingProxyType(dict(fields))


@functools.lru_cache(maxsize=16)
def _media_types(types: tuple[str, ...]) -> frozenset[str]:
    return frozenset(types)


def _build_admission(values: Mapping[str, Any]) -> Admission:
    return Admission(**{key: values[key] for key in ("state", "message") if key in values})


def _build_decision(values: Mapping[str, Any]) -> DecisionWire:
    return DecisionWire(
        **{
            key: values[key]
            for key in ("protocol", "endpoint", "state_field", "allowed_options")
            if key in values
        }
    )


def _build_request(values: Mapping[str, Any]) -> RequestRules:
    kwargs: dict[str, Any] = {
        key: values[key]
        for key in (
            "input_token_limit",
            "output_limit_field",
            "output_limit_default",
            "output_limit_cap",
            "output_limit_collapse",
            "allowed_parameters",
            "tool_schema",
            "tool_call_ids",
            "fast_mode",
            "prompt_cache",
            "prompt_cache_retention_seconds",
        )
        if key in values
    }
    parameters = values.get("parameters")
    kwargs["parameters"] = (
        MappingProxyType({name: ParameterRule(**rule) for name, rule in parameters.items()})
        if parameters
        else _EMPTY
    )
    kwargs["exclusive_parameters"] = tuple(
        tuple(group) for group in values.get("exclusive_parameters") or ()
    )
    for key in ("body_defaults", "extra_body", "extra_headers", "options"):
        kwargs[key] = _frozen(values.get(key))
    return RequestRules(**kwargs)


def _build_reasoning(values: Mapping[str, Any]) -> ReasoningWire:
    kwargs: dict[str, Any] = {
        key: values[key]
        for key in (
            "dialect",
            "supported",
            "control",
            "catalog_levels",
            "levels",
            "floor",
            "snap",
            "off",
            "unset",
            "mandatory",
            "budget_max",
            "effort_updates",
        )
        if key in values
    }
    kwargs["effort_map"] = _frozen(values.get("effort_map"))
    kwargs["options"] = _frozen(values.get("options"))
    if "budget" in values:
        kwargs["budget"] = BudgetRule(**values["budget"])
    return ReasoningWire(**kwargs)


def _build_response(values: Mapping[str, Any]) -> ResponseRules:
    return ResponseRules(
        reasoning_fields=tuple(values.get("reasoning_fields", ())),
        options=_frozen(values.get("options")),
    )


def _build_replay(values: Mapping[str, Any]) -> ReplayRules:
    return ReplayRules(
        **{
            key: values[key]
            for key in (
                "scope",
                "fidelity",
                "history_field",
                "echo_response_field",
                "echo_empty_on_tool_calls",
                "strip_when_off",
            )
            if key in values
        }
    )


def _build_media(values: Mapping[str, Any]) -> MediaRules:
    kwargs: dict[str, Any] = {
        key: values[key]
        for key in (
            "image_max_bytes",
            "request_max_bytes",
            "request_max_images",
            "image_max_dimension",
            "many_images_threshold",
            "many_images_max_dimension",
        )
        if key in values
    }
    if "types" in values:
        kwargs["types"] = _media_types(tuple(values["types"]))
    if resolution := values.get("image_resolution"):
        from core.attachments.images import ImageResolution

        kwargs["image_resolution"] = ImageResolution(*resolution)
    return MediaRules(**kwargs)

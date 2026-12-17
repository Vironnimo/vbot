"""At-load model assembly: canonical base + provider layer + overrides.

This module is the *backbone* of vBot's Model DB. It owns the smart part of the
load path — the part the handoff calls "Laden baut zusammen" (loading assembles).
The registry read path no longer reads one ``<provider>.json`` per provider; it
assembles each effective model from up to three layers, resolving a deterministic
canonical join, **live at load, with no network and no key**.

``ModelRegistry.load()`` stays the single public read surface; everything here is
hidden behind it. The two public entry points are :func:`load_canonical_layer`
(reads the provider-agnostic base once per Load) and
:func:`assemble_provider_model` (builds one effective per-model record from the
layers + the join). Callers outside ``core/models/`` should not import this module.

================================================================================
THE ON-DISK FILE-FORMAT CONTRACT  (Phase 3 must produce exactly this shape)
================================================================================

Each generated file is selected from the system or the runtime ``models/`` root
(:mod:`core.models.database`). Hand-maintained override files come from the
bundled system ``models/`` root so a newer runtime catalog cannot hide a
correction shipped or edited after that catalog refresh.

Three layers, each a different home with a clear responsibility:

1. CANONICAL layer — ``models.json`` (+ hand corrections ``models.overrides.json``)
   - Keyed by **canonical id** ``lab/model`` (e.g. ``"deepseek/deepseek-v4-pro"``).
   - Provider-agnostic base facts: ``name``, ``family``, ``capabilities``
     (incl. the lifted lab-spec ``reasoning`` ladder), ``context_window``,
     ``max_output_tokens``. NO ``provider_id`` (it is not a provider file).
   - ``models.overrides.json`` is keyed the same way and is a field-level patch
     over ``models.json`` (override wins, by the merge rules below).
   - BOTH files may be ABSENT — Phase 3 generates ``models.json``; until then the
     canonical layer is simply empty and assembly runs on provider+override only.
   - Shape::

       {
         "models": {
           "deepseek/deepseek-v4-pro": {
             "name": "DeepSeek V4 Pro",
             "family": "deepseek-v4",
             "capabilities": {
               "vision": false, "tools": true, "json_mode": true,
               "reasoning": {"supported": true, "control": "levels",
                             "levels": ["high", "max"]},
               "input_modalities": ["text"], "output_modalities": ["text"]
             },
             "context_window": 1000000,
             "max_output_tokens": 384000
           }
         }
       }

2. PROVIDER layer — ``<provider>.json`` (generated) + ``<provider>.overrides.json``
   (hand-maintained)
   - Keyed by **wire-id** — the exact id sent on the wire.
   - ``<provider>.json`` carries ``provider_id`` plus a ``models`` map. Each model
     holds what the provider/endpoint authoritatively reports, INCLUDING a
     ``capabilities.reasoning`` ladder that *deviates* from the lab spec when
     models.dev carries one for that provider. May carry an **auto** ``canonical``
     pointer (a top-level string on the model entry, written by Phase-3 refresh).
   - ``<provider>.overrides.json`` is keyed by wire-id, MAY omit ``provider_id``
     (the provider id is derived from the filename), and ALWAYS wins. It is the
     home for a **manual** ``canonical`` pointer and per-provider corrections.
     A file with ``discovered_only: true`` corrects only ids in the selected
     generated catalog, keeping availability subject to the installation's login.

3. (Adapter fallbacks at send time are out of scope here.)

The ``canonical`` pointer — the JSON key ``"canonical"`` on a provider/override
model entry — is an INTERNAL join key. It is stripped from the assembled record;
it is never a ``Model`` attribute and never goes on the wire.

================================================================================
THE DETERMINISTIC JOIN  (no fuzzy matching, ever)
================================================================================

For a provider model with wire-id ``W`` under provider ``P``, the canonical id is
resolved by :func:`resolve_canonical_id`:

1. **Explicit pointer wins.** ``override["canonical"] or provider_model["canonical"]``
   — a manual pointer (override layer) beats an auto pointer (provider layer);
   both are the JSON key ``"canonical"``.
2. **Else exact canonical-id match.** If ``W`` is itself exactly a key in the
   canonical layer, the canonical id is ``W``. (Covers OpenRouter/Mistral-style
   ``lab/model`` wire-ids that already equal the canonical id.)
3. **Else NO join.** The model runs on provider + override data only. A missed
   join is NOT an error — the join is enrichment, not a dependency.

================================================================================
THE 3-LAYER MERGE  (field-level "fill, don't overwrite", highest wins per field)
================================================================================

Precedence, highest first, applied PER top-level field:

  (1) ``<provider>.overrides.json``  (hand)      — always wins
  (2) ``<provider>.json``            (provider)   — what the provider reports
  (3) canonical record               (canonical)  — base/default, via the join

Rules (:func:`merge_layers`):

* For each top-level field, take the value from the HIGHEST layer that defines it.
  A ``null`` does NOT count as defining the field — it never overwrites a value a
  lower layer already supplied (so a provider's ``context_window: null`` lets the
  canonical window flow through, "fill, don't overwrite, don't un-fill"). The
  same null rule holds at every nested level below.
* ``capabilities`` is merged ONE LEVEL DEEP: each capability sub-field
  (``vision``, ``tools``, ``json_mode``, ``reasoning``, ``input_modalities``, …)
  is taken from the highest layer that defines THAT sub-field. This lets a
  provider model inherit ``reasoning`` from canonical while keeping its own other
  capabilities.
* ``capabilities.reasoning`` splits into two parts. Its control description
  (``supported``, ``control``, ``levels``, ``budget_max``) is ONE unit taken
  wholesale from the highest layer that defines any of those keys, so a ladder
  never mixes layers (a higher ``{"supported": true}`` without a ladder does not
  inherit a lower ladder). Every other reasoning fact (``mandatory``) merges per
  field, so a provider fact survives under an inherited canonical ladder.
* ``metadata`` is merged per Provider key, then per field:
  ``metadata.<key>.<field>`` is taken from the highest layer that defines it. A
  non-object value under a Provider key is taken wholesale.
* Any other nested object or list is taken WHOLESALE from the highest layer that
  defines it — never deep-merged or concatenated (modality lists, ``pricing``,
  ``connections``, ``task_options``, the field values inside ``metadata``).

The merged record is then stripped of ``"canonical"`` and handed to the typed
``Model`` construction in ``models.py``. It MUST satisfy the loader's required
fields (``name`` and ``capabilities`` with ``vision``, ``tools``, ``json_mode``
and ``reasoning.supported``); ``context_window`` and ``max_output_tokens`` stay
optional because absence means "unknown".
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from core.utils.log_conditions import LoggedConditions

_LOGGER = logging.getLogger("vbot.models")
# Every assembly (startup and each reload) meets the same data again: log each
# issue once per process, and a changed issue as a new one.
_LOGGED_ISSUES = LoggedConditions()

# Receives one message per Model DB file, entry or value that Load ignores. Load
# logs them; staged validation collects them so a refresh logs each issue once.
ModelDataIssueReport = Callable[[str], None]


def log_model_data_issue(message: str) -> None:
    """Default :data:`ModelDataIssueReport`: log the ignored data as a warning, once."""

    if _LOGGED_ISSUES.started(message):
        _LOGGER.warning("%s", message)


# The JSON key that points a provider/override model entry at its canonical id.
# Internal join key only — stripped from the assembled record, never a Model
# attribute, never on the wire (GLOSSARY: canonical id "geht nie auf den Draht").
CANONICAL_POINTER_KEY = "canonical"

# Canonical layer files of a Model DB root. Both may be absent; an absent file
# contributes an empty layer.
CANONICAL_FILE_NAME = "models.json"
CANONICAL_OVERRIDES_FILE_NAME = "models.overrides.json"

# The capabilities sub-object merges a level deeper than the top level, so a
# provider model can inherit ``reasoning`` from canonical while overriding its own
# other capability sub-fields.
CAPABILITIES_FIELD = "capabilities"
REASONING_FIELD = "reasoning"
# ``metadata`` merges per Provider key, then per field.
METADATA_FIELD = "metadata"
# The reasoning control description: taken as one unit from one layer. Every
# other reasoning key is an independent fact merged per field.
REASONING_CONTROL_FIELDS = frozenset({"supported", "control", "levels", "budget_max"})

_Merge = Callable[[Mapping[str, Any], Mapping[str, Any]], dict[str, Any]]


def load_canonical_layer(
    canonical_file: Path | None,
    overrides_file: Path | None,
    *,
    report: ModelDataIssueReport = log_model_data_issue,
) -> dict[str, dict[str, Any]]:
    """Load and merge the canonical base + canonical overrides, keyed by canonical id.

    Reads the generated ``models.json`` and applies the hand-maintained
    ``models.overrides.json`` on top (override wins per field — the same merge
    rule used between provider layers). Both files are optional: an absent base
    yields an empty layer; an absent overrides file leaves the base untouched, so
    assembly still loads every provider model without a canonical layer.

    Args:
        canonical_file: The selected ``models.json``, or ``None`` when no root
            has one.
        overrides_file: The authoritative ``models.overrides.json``.
        report: Receives each ignored invalid file or entry.

    Returns:
        A mapping ``canonical_id -> canonical record`` (plain dicts). Empty when
        no canonical file exists.
    """

    base = _read_models_map(canonical_file, report) if canonical_file is not None else {}
    overrides = _read_models_map(overrides_file, report) if overrides_file is not None else {}

    canonical: dict[str, dict[str, Any]] = {
        canonical_id: dict(record) for canonical_id, record in base.items()
    }
    for canonical_id, override_record in overrides.items():
        existing = canonical.get(canonical_id)
        if existing is None:
            canonical[canonical_id] = dict(override_record)
        else:
            try:
                canonical[canonical_id] = _merge_two(existing, override_record)
            except RecursionError:
                report(f"Ignoring overly nested Model DB override for '{canonical_id}'")
    return canonical


def resolve_canonical_id(
    wire_id: str,
    provider_model: Mapping[str, Any],
    override_model: Mapping[str, Any] | None,
    canonical_layer: Mapping[str, Any],
) -> str | None:
    """Resolve the canonical id for one provider model — deterministic, no fuzzy.

    Resolution order (handoff "Der kanonische Join"):

    1. Explicit ``canonical`` pointer wins — the manual pointer in the override
       layer beats the auto pointer in the provider layer.
    2. Else an exact canonical-id match: ``wire_id`` is itself a key in the
       canonical layer.
    3. Else ``None`` — no join (not an error; the model runs standalone).

    Args:
        wire_id: The provider wire-id (the per-provider file key).
        provider_model: The provider-layer model entry.
        override_model: The override-layer model entry, or ``None`` when absent.
        canonical_layer: The loaded canonical layer (canonical id -> record).

    Returns:
        The canonical id to join against, or ``None`` for no join.
    """

    explicit = None
    if override_model is not None:
        explicit = override_model.get(CANONICAL_POINTER_KEY)
    if explicit is None:
        explicit = provider_model.get(CANONICAL_POINTER_KEY)
    if isinstance(explicit, str) and explicit:
        return explicit

    if wire_id in canonical_layer:
        return wire_id

    return None


def assemble_provider_model(
    wire_id: str,
    provider_model: Mapping[str, Any],
    override_model: Mapping[str, Any] | None,
    canonical_layer: Mapping[str, Any],
) -> dict[str, Any]:
    """Build the effective per-model record from the three layers + the join.

    Resolves the canonical id, then merges canonical (lowest) → provider →
    override (highest) field-by-field, and strips the internal ``canonical``
    pointer from the result. The returned dict is the input to the typed
    ``Model`` construction in ``models.py``.

    Args:
        wire_id: The provider wire-id.
        provider_model: The provider-layer model entry.
        override_model: The override-layer model entry, or ``None``.
        canonical_layer: The loaded canonical layer.

    Returns:
        The assembled effective model record (a plain dict), without the
        ``canonical`` pointer.
    """

    return _plain_record(
        _assemble_provider_record(wire_id, provider_model, override_model, canonical_layer)
    )


def _assemble_provider_record(
    wire_id: str,
    provider_model: Mapping[str, Any],
    override_model: Mapping[str, Any] | None,
    canonical_layer: Mapping[str, Any],
) -> dict[str, Any]:
    """Assemble a record with borrowed leaves for immediate typed Model construction."""
    canonical_id = resolve_canonical_id(wire_id, provider_model, override_model, canonical_layer)
    canonical_record = canonical_layer.get(canonical_id) if canonical_id is not None else None

    layers = [layer for layer in (canonical_record, provider_model, override_model) if layer]
    merged = _merge_layers(layers)
    merged.pop(CANONICAL_POINTER_KEY, None)
    return merged


def merge_layers(layers: list[Mapping[str, Any]]) -> dict[str, Any]:
    """Merge layers low-to-high, "fill, don't overwrite", highest wins per field.

    ``layers`` is ordered lowest-precedence first. For every top-level field the
    value from the highest layer that defines it wins. ``capabilities`` is merged
    one level deep (each capability sub-field from its highest definer), with the
    reasoning control description as one unit and other reasoning facts per
    field; ``metadata`` merges per Provider key, then per field. Every other
    nested object or list is taken wholesale.

    Args:
        layers: Layer records ordered from lowest to highest precedence.

    Returns:
        The merged record (a fresh plain dict; inputs are never mutated).
    """

    return _plain_record(_merge_layers(layers))


def _merge_layers(layers: list[Mapping[str, Any]]) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for layer in layers:
        merged = _merge_two(merged, layer)
    return merged


def _merge_two(low: Mapping[str, Any], high: Mapping[str, Any]) -> dict[str, Any]:
    """Field-level merge of two layers; ``high`` wins per field (see the module rules)."""

    return _merge_fields(low, high, _record_field_merge)


def _merge_fields(
    low: Mapping[str, Any],
    high: Mapping[str, Any],
    nested: Callable[[str], _Merge | None],
) -> dict[str, Any]:
    """Merge two objects per key; ``high`` wins unless its value is ``null``.

    A higher ``null`` means "unknown", not "erase": it fills an absent key but
    never clobbers a value a lower layer supplied (e.g. a provider's
    ``context_window: null`` never shadows the canonical window). ``nested``
    names the merge for a key whose two values are both objects; ``None`` takes
    the higher value wholesale. Neither input is mutated.
    """

    # Only the objects being merged change. A public record copies the winning
    # leaves once; the registry freezes them directly in its typed Model.
    result = dict(low)
    for key, value in high.items():
        current = result.get(key)
        if value is None:
            if current is None:
                result[key] = None
            continue
        merge = nested(key)
        if (
            merge is not None
            and isinstance(value, (dict, Mapping))
            and isinstance(current, (dict, Mapping))
        ):
            result[key] = merge(current, value)
        else:
            result[key] = value
    return result


def _record_field_merge(key: str) -> _Merge | None:
    if key == CAPABILITIES_FIELD:
        return _merge_capabilities
    if key == METADATA_FIELD:
        return _merge_metadata
    return None


def _merge_capabilities(low: Mapping[str, Any], high: Mapping[str, Any]) -> dict[str, Any]:
    return _merge_fields(
        low, high, lambda key: _merge_reasoning if key == REASONING_FIELD else None
    )


def _merge_reasoning(low: Mapping[str, Any], high: Mapping[str, Any]) -> dict[str, Any]:
    """Take the control description as one unit; merge other reasoning facts per field."""

    if any(high.get(key) is not None for key in REASONING_CONTROL_FIELDS):
        low = {key: value for key, value in low.items() if key not in REASONING_CONTROL_FIELDS}
    return _merge_flat(low, high)


def _merge_metadata(low: Mapping[str, Any], high: Mapping[str, Any]) -> dict[str, Any]:
    return _merge_fields(low, high, lambda key: _merge_flat)


def _merge_flat(low: Mapping[str, Any], high: Mapping[str, Any]) -> dict[str, Any]:
    return _merge_fields(low, high, lambda key: None)


def _read_models_map(path: Path, report: ModelDataIssueReport) -> dict[str, Any]:
    """Return the ``models`` map of a canonical file, or ``{}`` when absent.

    A missing file is the expected case before Phase 3 generates the canonical
    layer, so absence is not an error — it yields an empty layer.
    """

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, Mapping):
            raise ValueError("the root must be an object")
        if "provider_id" in data:
            raise ValueError("a canonical layer cannot declare a 'provider_id'")
        models = data.get("models", {})
        if not isinstance(models, dict):
            raise ValueError("'models' must be an object")
    except FileNotFoundError:
        return {}
    except (OSError, RecursionError, ValueError) as exc:
        report(f"Ignoring invalid Model DB canonical file '{path}': {exc}")
        return {}

    valid_models: dict[str, Any] = {}
    for canonical_id, record in models.items():
        if isinstance(record, Mapping):
            valid_models[canonical_id] = record
            continue
        report(
            f"Ignoring invalid Model DB canonical entry '{canonical_id}' in '{path}': "
            "record must be an object"
        )
    return valid_models


def _plain_record(record: Mapping[str, Any]) -> dict[str, Any]:
    return {key: _plain(item) for key, item in record.items()}


def _plain(value: Any) -> Any:
    """Deep-copy a JSON value into plain dict/list/scalar containers.

    Keeps the merge non-mutating: nested mappings/lists are copied so an
    assembled record never aliases a layer's nested structure.
    """

    if value is None or type(value) in (str, int, float, bool):
        return value
    if type(value) is dict or isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_plain(item) for item in value]
    return value

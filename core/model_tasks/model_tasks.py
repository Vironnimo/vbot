"""Central task-model bindings, targets, and discovery service."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, cast

from core.model_tasks._binding_config import normalize_fallbacks
from core.model_tasks.constants import (
    SUPPORTED_TASK_TYPES,
    TASK_DECISION,
    TASK_IMAGE_GENERATION,
    TASK_IMAGE_UNDERSTANDING,
    TASK_MUSIC_GENERATION,
    TASK_TEXT_EMBEDDING,
    TASK_VIDEO_GENERATION,
)
from core.model_tasks.decision_profile import DecisionProfile, decision_profile
from core.model_tasks.embedding_profiles import embedding_profile
from core.model_tasks.image_profile import (
    ImageProfile,
    ImageWire,
    build_image_profile,
    image_wire,
)
from core.model_tasks.local_targets import (
    DEFAULT_LOCAL_TASK_TARGET_REGISTRY,
    LocalTaskTargetDescriptor,
    LocalTaskTargetError,
    LocalTaskTargetRegistry,
)
from core.model_tasks.options import (
    TaskModelOptionSchema,
    TaskModelOptionValidationError,
    option_schema_for,
    validate_task_model_options,
    validate_text_embedding_options,
)
from core.models import ModelQuery
from core.providers.account_catalogs import account_model_routes
from core.providers.accounts import compose_connection_id, validate_account_id
from core.providers.providers import model_has_zdr, model_is_local
from core.providers.wire_profile import WireProfile
from core.providers.wire_profiles import standalone_wire_binding
from core.utils.errors import ConfigError, StorageError, VBotError

JsonObject = dict[str, Any]
TaskModelTargetKind = Literal["provider", "local"]


class TaskModelError(VBotError):
    """Base class for expected task-model errors."""


class TaskModelValidationError(TaskModelError):
    """Raised when a task-model payload or target id is malformed."""

    invalid_target: bool = False


@dataclass(frozen=True)
class TaskModelBinding:
    """Persisted binding from a task type to one concrete target."""

    task_type: str
    target: str
    options: Mapping[str, Any] = field(default_factory=dict)

    fallbacks: tuple[TaskModelBinding, ...] = ()

    def to_dict(self) -> JsonObject:
        result: JsonObject = {"target": self.target, "options": dict(self.options)}
        if self.fallbacks:
            result["fallbacks"] = [binding.to_dict() for binding in self.fallbacks]
        return result


@dataclass(frozen=True)
class TaskModelTargetRef:
    """Parsed task-model target id."""

    kind: TaskModelTargetKind
    target: str
    provider_id: str = ""
    model_id: str = ""
    connection_id: str = ""
    local_connection_id: str = ""
    account_id: str = ""
    local_id: str = ""

    @property
    def identity(self) -> tuple[str, ...]:
        """Ignore spelling differences while retaining any Account in the Connection ID."""
        return self.kind, self.provider_id, self.model_id, self.connection_id, self.local_id


@dataclass(frozen=True)
class TaskModelTarget:
    """Client-facing task-model target descriptor."""

    id: str
    kind: TaskModelTargetKind
    label: str
    task_types: tuple[str, ...]
    usable: bool
    provider_id: str = ""
    model_id: str = ""
    connection_id: str = ""
    connection_label: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)
    facts: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> JsonObject:
        return {
            "id": self.id,
            "kind": self.kind,
            "provider_id": self.provider_id,
            "model_id": self.model_id,
            "connection_id": self.connection_id,
            "connection_label": self.connection_label,
            "label": self.label,
            "task_types": list(self.task_types),
            "usable": self.usable,
            "metadata": dict(self.metadata),
            "facts": dict(self.facts),
        }


def validate_task_type(task_type: str) -> str:
    """Return a normalized task type or raise a validation error."""

    if not isinstance(task_type, str) or task_type not in SUPPORTED_TASK_TYPES:
        allowed = ", ".join(sorted(SUPPORTED_TASK_TYPES))
        raise TaskModelValidationError(f"Unsupported task type '{task_type}'. Supported: {allowed}")
    return task_type


def parse_task_model_target_id(target: str) -> TaskModelTargetRef:
    """Parse a provider or local task-model target id.

    Provider targets use ``provider/model::connection[:account]``; the
    connection part may also carry a redundant ``provider:`` prefix.
    """

    if not isinstance(target, str) or not target.strip():
        raise TaskModelValidationError("Task model target must be a non-empty string")

    normalized_target = target.strip()
    if normalized_target.startswith("local/"):
        local_id = normalized_target.removeprefix("local/")
        if not local_id or "::" in local_id or "/" in local_id:
            raise TaskModelValidationError(f"Invalid local task model target: {target}")
        return TaskModelTargetRef(kind="local", target=normalized_target, local_id=local_id)

    model_part, separator, connection_part = normalized_target.partition("::")
    if separator != "::" or not connection_part:
        raise TaskModelValidationError(
            "Provider task model targets must include a connection suffix, "
            "for example openrouter/openai/gpt-4o-transcribe::api-key"
        )

    provider_id, slash, model_id = model_part.partition("/")
    if slash != "/" or not provider_id or not model_id:
        raise TaskModelValidationError(f"Invalid provider task model target: {target}")

    local_connection_id = connection_part
    provider_prefix = f"{provider_id}:"
    if local_connection_id.startswith(provider_prefix):
        local_connection_id = local_connection_id.removeprefix(provider_prefix)
    if not local_connection_id:
        raise TaskModelValidationError(f"Invalid provider task model target: {target}")

    account_id = ""
    bare_connection_id, account_separator, account_part = local_connection_id.partition(":")
    if account_separator:
        if not bare_connection_id:
            raise TaskModelValidationError(f"Invalid provider task model target: {target}")
        try:
            account_id = validate_account_id(account_part)
        except ConfigError as error:
            raise TaskModelValidationError(
                f"Invalid account id in task model target '{target}': {error}"
            ) from error
        local_connection_id = bare_connection_id

    return TaskModelTargetRef(
        kind="provider",
        target=normalized_target,
        provider_id=provider_id,
        model_id=model_id,
        connection_id=compose_connection_id(provider_id, local_connection_id, account_id or None),
        local_connection_id=local_connection_id,
        account_id=account_id,
    )


def public_provider_target_id(provider_id: str, model_id: str, local_connection_id: str) -> str:
    """Return the settings-facing provider target id."""

    return f"{provider_id}/{model_id}::{local_connection_id}"


def task_model_targets_equal(left: str | None, right: str | None) -> bool:
    """Compare binding identity without rewriting stored target spellings."""

    if not isinstance(left, str) or not isinstance(right, str):
        return False
    if left.strip() == right.strip():
        return True
    try:
        left_ref = parse_task_model_target_id(left)
        right_ref = parse_task_model_target_id(right)
    except TaskModelValidationError:
        return False
    return left_ref.identity == right_ref.identity


#: OpenRouter's own router Models pick another Model per request, so they
#: have no fixed media settings or per-call choices to offer.
_ROUTER_MODEL_PREFIX = "openrouter/"
_GENERATION_TASKS = frozenset({TASK_IMAGE_GENERATION, TASK_VIDEO_GENERATION, TASK_MUSIC_GENERATION})


def model_supports_task(model: Any, task_type: str) -> bool:
    """Return whether a Model can execute one specialized task.

    Image understanding is defined by the request and response modalities
    actually used at runtime. A hand-written ``task_types`` list (a Custom
    Provider Model or an override) may omit the derived tag even when its
    modality declarations are accurate, so that task must not depend on it.
    Music Models also read images but answer with a track, not an analysis.

    Media generation excludes router Models. Video generation also needs a
    published duration choice: Models without one edit or upscale a video,
    or animate an avatar, and cannot run from a prompt alone. Decision target
    expansion additionally checks the selected Connection's native route.
    """

    capabilities = getattr(model, "capabilities", None)
    task_types = getattr(capabilities, "task_types", ()) or ()
    if task_type == TASK_IMAGE_UNDERSTANDING:
        input_modalities = set(getattr(capabilities, "input_modalities", ()) or ())
        output_modalities = set(getattr(capabilities, "output_modalities", ()) or ())
        return (
            {"text", "image"}.issubset(input_modalities)
            and "text" in output_modalities
            and TASK_MUSIC_GENERATION not in task_types
        )
    if task_type not in task_types:
        return False
    if task_type in _GENERATION_TASKS and str(getattr(model, "model_id", "")).startswith(
        _ROUTER_MODEL_PREFIX
    ):
        return False
    if task_type == TASK_VIDEO_GENERATION:
        task_options = getattr(capabilities, "task_options", None)
        facts = task_options.get(task_type) if isinstance(task_options, Mapping) else None
        parameters = facts.get("parameters") if isinstance(facts, Mapping) else None
        return isinstance(parameters, Mapping) and "duration" in parameters
    return True


class TaskModelService:
    """Resolve specialized task-model settings, targets, and option schemas."""

    def __init__(
        self,
        providers: Any,
        models: Any,
        credentials: Any,
        storage: Any,
        *,
        local_targets: LocalTaskTargetRegistry | None = None,
        wire_profile_resolver: Callable[[str, str, str], WireProfile] | None = None,
    ) -> None:
        self._providers = providers
        self._models = models
        self._credentials = credentials
        self._storage = storage
        self._local_targets = local_targets or DEFAULT_LOCAL_TASK_TARGET_REGISTRY
        self._wire_profile_resolver = wire_profile_resolver

    def settings(self) -> JsonObject:
        """Return normalized persisted task-model settings."""

        return cast(JsonObject, self._storage.load_model_task_settings())

    def update(
        self,
        model_tasks: Mapping[str, Any],
        *,
        base: Mapping[str, Any] | None = None,
    ) -> JsonObject:
        """Persist task-model settings and return the normalized section.

        ``base`` is the caller's view of the bindings it edits, in the update's
        shape. Storage refuses the write with ``SettingsConflictError`` when a
        value it would change no longer matches that view.
        """

        prepared = self.prepare_update(model_tasks)
        return cast(JsonObject, self._storage.update_model_task_settings(prepared, base=base))

    def patch_options(
        self,
        task_type: str,
        *,
        set_values: Mapping[str, Any] | None = None,
        unset_names: tuple[str, ...] = (),
    ) -> JsonObject:
        """Set or remove option fields while preserving every untouched sibling."""

        normalized_task_type = validate_task_type(task_type)
        binding = self.binding_for(normalized_task_type)
        schema = self.options(normalized_task_type, binding.target)
        available = {field.name for field in schema.fields}
        options = dict(binding.options)
        unknown_unsets = sorted(set(unset_names) - available - set(options))
        if unknown_unsets:
            choices = ", ".join(sorted(available)) or "none"
            raise TaskModelValidationError(
                f"Unsupported {normalized_task_type} options: {', '.join(unknown_unsets)}; "
                f"available: {choices}"
            )

        # A stored option the schema no longer offers never blocks an edit of
        # its siblings; it is dropped with this save.
        options = {name: value for name, value in options.items() if name in available}
        options.update(dict(set_values or {}))
        for name in unset_names:
            options.pop(name, None)
        self.validate_binding(
            normalized_task_type,
            {"target": binding.target, "options": options},
        )
        return cast(
            JsonObject,
            self._storage.update_model_task_settings(
                {normalized_task_type: {"target": binding.target, "options": options}}
            ),
        )

    def validate_binding(self, task_type: str, raw_binding: Mapping[str, Any]) -> None:
        """Validate one complete binding against its concrete Model schema."""

        normalized_task_type = validate_task_type(task_type)
        if not isinstance(raw_binding, Mapping):
            raise TaskModelValidationError(f"{normalized_task_type} binding must be an object")
        target = raw_binding.get("target")
        options = raw_binding.get("options", {})
        if not isinstance(target, str) or not target.strip():
            raise TaskModelValidationError(
                f"{normalized_task_type} target must be a non-empty string"
            )
        if not isinstance(options, Mapping):
            raise TaskModelValidationError(f"{normalized_task_type} options must be an object")
        try:
            fallbacks = normalize_fallbacks(
                normalized_task_type, raw_binding.get("fallbacks", []), primary_target=target
            )
        except StorageError as exc:
            raise TaskModelValidationError(str(exc)) from exc
        for fallback in fallbacks:
            self.validate_binding(normalized_task_type, fallback)

        normalized_target = target.strip()
        try:
            self._validate_target(normalized_task_type, normalized_target)
        except TaskModelValidationError as error:
            error.invalid_target = True
            raise
        _validate_binding_options(self.options(normalized_task_type, normalized_target), options)

    def prepare_update(
        self, model_tasks: Mapping[str, Any], *, current: Mapping[str, Any] | None = None
    ) -> JsonObject:
        """Validate and normalize the changed bindings for a Settings transaction."""
        # Settings also imports Task Model target parsing during initialization.
        from core.settings import settings_values_equal

        if not isinstance(model_tasks, Mapping):
            raise TaskModelValidationError("Task model settings must be an object")

        if current is None:
            current = self.settings()
        prepared: JsonObject = {}
        for raw_task_type, raw_binding in model_tasks.items():
            task_type = validate_task_type(raw_task_type)
            if not isinstance(raw_binding, Mapping):
                raise TaskModelValidationError(f"{task_type} binding must be an object")
            unsupported = sorted(set(raw_binding) - {"target", "options", "fallbacks"})
            if unsupported:
                raise TaskModelValidationError(
                    f"Unsupported {task_type} binding fields: {', '.join(unsupported)}"
                )

            previous = current.get(task_type, {})
            previous_target = previous.get("target", "") if isinstance(previous, Mapping) else ""
            target = raw_binding.get("target", previous_target)
            if not isinstance(target, str):
                raise TaskModelValidationError(f"{task_type} target must be a string")
            target = target.strip()
            if not target:
                prepared[task_type] = {"target": ""}
                continue

            target_changed = not task_model_targets_equal(target, previous_target)
            previous_fallbacks = previous.get("fallbacks", [])
            raw_fallbacks = raw_binding.get("fallbacks", previous_fallbacks)
            promoted = None
            if target_changed and "fallbacks" not in raw_binding:
                # A sparse target change can promote an existing route. Only
                # remove it from an inherited chain, never repair an explicit one.
                for index, entry in enumerate(previous_fallbacks):
                    if task_model_targets_equal(target, entry["target"]):
                        promoted = entry
                        raw_fallbacks = previous_fallbacks[:index] + previous_fallbacks[index + 1 :]
                        break
            if "options" in raw_binding:
                raw_options = raw_binding["options"]
            elif promoted is not None:
                raw_options = promoted.get("options", {})
            elif target_changed:
                raw_options = {}
            else:
                raw_options = previous.get("options", {}) if isinstance(previous, Mapping) else {}
            if not isinstance(raw_options, Mapping):
                raise TaskModelValidationError(f"{task_type} options must be an object")
            options: JsonObject = dict(raw_options)
            stored = previous.get("options") if isinstance(previous, Mapping) else None
            previous_options: Mapping[str, Any] = stored if isinstance(stored, Mapping) else {}
            try:
                fallbacks = normalize_fallbacks(task_type, raw_fallbacks, primary_target=target)
            except StorageError as exc:
                raise TaskModelValidationError(str(exc)) from exc
            options_changed = not settings_values_equal(options, previous_options)
            if not (target_changed or options_changed) and settings_values_equal(
                fallbacks, previous_fallbacks
            ):
                continue
            if promoted is not None and options:
                options = self._without_stale_options(
                    task_type, target, options, promoted.get("options", {})
                )
            elif not target_changed and options_changed:
                options = self._without_stale_options(task_type, target, options, previous_options)
            binding: JsonObject = {"target": target, "options": options}
            if "fallbacks" in raw_binding or "fallbacks" in previous:
                binding["fallbacks"] = fallbacks
            if target_changed or not settings_values_equal(options, previous_options):
                self.validate_binding(task_type, {"target": target, "options": options})
            for fallback in fallbacks:
                previous_fallback = next(
                    (
                        old
                        for old in previous_fallbacks
                        if task_model_targets_equal(fallback["target"], old["target"])
                    ),
                    None,
                )
                if previous_fallback is not None:
                    if settings_values_equal(
                        fallback["options"], previous_fallback.get("options", {})
                    ):
                        continue
                    fallback["options"] = self._without_stale_options(
                        task_type,
                        fallback["target"],
                        fallback["options"],
                        previous_fallback.get("options", {}),
                    )
                self.validate_binding(task_type, fallback)
            prepared[task_type] = binding
        return prepared

    def _without_stale_options(
        self,
        task_type: str,
        target: str,
        options: Mapping[str, Any],
        previous_options: Mapping[str, Any],
    ) -> JsonObject:
        """Drop carried-over options the target's current schema no longer offers.

        Only an unchanged stored value is dropped; a name the caller sends
        with a new value still fails validation, so a typo is never ignored.
        """

        from core.settings import settings_values_equal

        try:
            available = {field.name for field in self.options(task_type, target).fields}
        except VBotError, ValueError:
            return dict(options)
        return {
            name: value
            for name, value in options.items()
            if name in available
            or name not in previous_options
            or not settings_values_equal(previous_options[name], value)
        }

    def _validate_target(
        self, task_type: str, target: str, *, require_usable: bool = False
    ) -> TaskModelTargetRef:
        target_ref = parse_task_model_target_id(target)
        if target_ref.kind == "local":
            descriptor = self._resolve_local_target(target_ref.local_id)
            if task_type not in descriptor.task_types:
                raise TaskModelValidationError(
                    f"Local target {target!r} does not support {task_type}"
                )
            return target_ref

        model = self._resolve_model(target_ref.provider_id, target_ref.model_id)
        if model is None:
            raise TaskModelValidationError(f"Unknown Model target {target!r}")
        if not model_supports_task(model, task_type):
            raise TaskModelValidationError(f"Model target {target!r} does not support {task_type}")
        if not model.allows_connection(target_ref.local_connection_id):
            raise TaskModelValidationError(
                f"Model target {target!r} does not allow Connection "
                f"{target_ref.local_connection_id!r}"
            )
        try:
            provider = self._providers.get(target_ref.provider_id)
        except KeyError as error:
            raise TaskModelValidationError(
                f"Unknown Provider {target_ref.provider_id!r} in target {target!r}"
            ) from error
        if not any(
            connection.id == target_ref.local_connection_id for connection in provider.connections
        ):
            raise TaskModelValidationError(
                f"Unknown Connection {target_ref.local_connection_id!r} in target {target!r}"
            )
        if task_type == TASK_DECISION and not self.decision_profile(target_ref).supported:
            raise TaskModelValidationError(f"Model target {target!r} has no native Decision route")

        if self._credentials.is_usable(target_ref.provider_id, target_ref.connection_id):
            route = account_model_routes(
                self._credentials, target_ref.provider_id, target_ref.connection_id
            )(target_ref.model_id)
            if route is None:
                raise TaskModelValidationError(
                    f"No Account on this Connection can use Model target {target!r}"
                )
            if route != target_ref.connection_id:
                suffix = route.removeprefix(f"{target_ref.provider_id}:")
                return parse_task_model_target_id(
                    public_provider_target_id(target_ref.provider_id, target_ref.model_id, suffix)
                )
        elif require_usable:
            raise TaskModelValidationError(
                f"The configured {task_type} Connection is disabled or has no usable Account"
            )
        return target_ref

    def binding_for(self, task_type: str) -> TaskModelBinding:
        """Return the configured binding for *task_type*."""

        binding = self._configured_binding(task_type)
        if binding is None:
            raise TaskModelError(f"No task model configured for {task_type}")
        return binding

    def _configured_binding(self, task_type: str) -> TaskModelBinding | None:
        normalized_task_type = validate_task_type(task_type)
        settings = self.settings()
        binding = settings.get(normalized_task_type)
        if not isinstance(binding, Mapping):
            return None
        target = binding.get("target")
        if not isinstance(target, str) or not target:
            return None
        options = binding.get("options")
        return TaskModelBinding(
            task_type=normalized_task_type,
            target=target,
            options=dict(options) if isinstance(options, Mapping) else {},
            fallbacks=tuple(
                TaskModelBinding(
                    normalized_task_type, item["target"], dict(item.get("options", {}))
                )
                for item in binding.get("fallbacks", [])
            ),
        )

    def list_targets(self, task_type: str) -> list[TaskModelTarget]:
        """Return usable provider and local targets for *task_type*."""

        normalized_task_type = validate_task_type(task_type)
        targets: list[TaskModelTarget] = []
        targets.extend(self._provider_targets(normalized_task_type))
        targets.extend(self._local_task_targets(normalized_task_type))
        return sorted(targets, key=lambda target: (target.kind, target.label.lower(), target.id))

    def binding_is_usable(self, task_type: str | TaskModelBinding) -> bool:
        """Check the supplied binding snapshot or load one for the given task type."""

        try:
            primary = (
                task_type
                if isinstance(task_type, TaskModelBinding)
                else self.binding_for(task_type)
            )
        except VBotError:
            return False
        for binding in (primary, *primary.fallbacks):
            try:
                target_ref = self.validate_execution_target(binding)
                self.options_with_defaults(binding)
                if (
                    target_ref.kind == "local"
                    and not self._local_targets.get(target_ref.local_id).can_execute()
                ):
                    continue
                return True
            except VBotError, ValueError:
                continue
        return False

    def validate_execution_target(self, binding: TaskModelBinding) -> TaskModelTargetRef:
        """Validate the selected binding against live target and credential state.

        Save-time validation and target discovery cannot authorize a later
        execution: catalog restrictions, Connection enablement, and Accounts
        can change while the stored binding remains unchanged. Validate the
        exact binding snapshot the execution will use, without rereading it.
        Local executors retain ownership of their availability/error details.
        """

        return self._validate_target(binding.task_type, binding.target, require_usable=True)

    def options(self, task_type: str, target: str) -> TaskModelOptionSchema:
        """Return the backend-owned option schema for a target.

        Provider targets get their schema from :mod:`core.model_tasks.options`
        for the target's resolved Model (voices, published parameters) and,
        for image generation, the Connection's wire, so Settings offer what
        that wire sends. A Model missing from the registry gets the
        Provider-level fallback. The registry and the target's local
        Connection id also reach the builder, so live voice backend choices
        match between the Settings UI and save validation.

        Local targets get the schema declared by the registered
        descriptor — future user-configured local engines advertise their
        own fields through ``LocalTaskTargetDescriptor.option_fields`` so
        the Settings UI can render them generically.
        """

        normalized_task_type = validate_task_type(task_type)
        target_ref = parse_task_model_target_id(target)
        if target_ref.kind == "local":
            descriptor = self._resolve_local_target(target_ref.local_id)
            return TaskModelOptionSchema(
                task_type=normalized_task_type,
                target=target_ref.target,
                fields=descriptor.option_fields,
            )
        model = self._resolve_model(target_ref.provider_id, target_ref.model_id)
        if normalized_task_type == TASK_DECISION:
            return option_schema_for(
                normalized_task_type,
                target_ref.provider_id,
                target_ref.target,
                model=model,
                decision_wire=self.decision_profile(target_ref).wire,
            )
        return option_schema_for(
            normalized_task_type,
            target_ref.provider_id,
            target_ref.target,
            model=model,
            wire=self._image_wire(target_ref, model),
        )

    def decision_profile(self, target_ref: TaskModelTargetRef) -> DecisionProfile:
        """Return the same native contract for selection, Settings and execution."""
        resolver = self._wire_profile_resolver
        if resolver is not None:
            wire = resolver(
                target_ref.provider_id, target_ref.local_connection_id, target_ref.model_id
            )
        else:
            binding = standalone_wire_binding(
                provider_id=target_ref.provider_id,
                connection_id=target_ref.local_connection_id,
                protocols=("chat_completions", "responses", "ollama_chat"),
                model_lookup=lambda model_id: self._resolve_model(target_ref.provider_id, model_id),
            )
            wire = binding.profile(target_ref.model_id)
        return decision_profile(
            self.model_for_target(target_ref), wire.decision, target_ref.local_connection_id
        )

    def image_profile(self, target_ref: TaskModelTargetRef) -> ImageProfile:
        """Return what an image generation target offers on its Connection's wire.

        Settings fields, the image Tool's per-call choices and the request
        translation all read this profile, so they agree for every Model and
        Connection (`core/model_tasks/image_profile.py`).
        """

        if target_ref.kind == "local":
            return build_image_profile(None, "unsupported")
        model = self._resolve_model(target_ref.provider_id, target_ref.model_id)
        return build_image_profile(model, self._image_wire(target_ref, model))

    def _image_wire(self, target_ref: TaskModelTargetRef, model: Any | None) -> ImageWire:
        try:
            provider = self._providers.get(target_ref.provider_id)
        except KeyError:
            return image_wire(target_ref.provider_id, target_ref.provider_id, None, model)
        connection = next(
            (
                connection
                for connection in provider.connections
                if connection.id == target_ref.local_connection_id
            ),
            None,
        )
        return image_wire(
            target_ref.provider_id,
            getattr(provider, "adapter", target_ref.provider_id),
            getattr(connection, "mode", None),
            model,
        )

    def model_for_target(self, target_ref: TaskModelTargetRef) -> Any | None:
        """Return the resolved ``Model`` for a parsed target, or ``None``.

        Local targets have no provider model, so they resolve to ``None``;
        provider targets delegate to the same registry lookup the option-schema
        builder uses, so an unknown model resolves to ``None`` rather than
        raising. Valid override-only Models are already assembled by the registry.
        The image execution layer uses this to route per-call knobs against the
        model's advertised ``task_options``.
        """

        if target_ref.kind == "local":
            return None
        return self._resolve_model(target_ref.provider_id, target_ref.model_id)

    def _resolve_local_target(self, local_id: str) -> LocalTaskTargetDescriptor:
        try:
            return self._local_targets.get(local_id)
        except LocalTaskTargetError as error:
            raise TaskModelValidationError(str(error)) from error

    def _resolve_model(self, provider_id: str, model_id: str) -> Any | None:
        """Return the registry's ``Model`` for *(provider_id, model_id)*, or ``None``.

        Unknown Models use provider-level conservative schema defaults.
        """

        try:
            return self._models.get(provider_id, model_id)
        except KeyError:
            return None

    def option_details(self, task_type: str, target: str | None = None) -> JsonObject:
        """Show the full editable schema and preview even a binding that needs repair."""

        if target is None:
            binding = self.binding_for(task_type)
            target = binding.target
            configured = dict(binding.options)
        else:
            primary = self._configured_binding(task_type)
            configured = {}
            if primary is not None:
                for entry in (primary, *primary.fallbacks):
                    if task_model_targets_equal(entry.target, target):
                        configured = dict(entry.options)
                        break
        schema = self.options(task_type, target)
        _, effective = _effective_options(schema, configured)
        return {
            **schema.to_dict(),
            "configured_options": configured,
            "effective_options": effective,
        }

    def options_with_defaults(self, binding: TaskModelBinding) -> JsonObject:
        """Return validated execution options merged over schema defaults."""

        schema = self.options(binding.task_type, binding.target)
        active, effective = _effective_options(schema, binding.options)
        _validate_binding_options(active, effective)
        return effective

    def _provider_targets(self, task_type: str) -> list[TaskModelTarget]:
        """Return provider targets for *task_type*, filtered by capability and credentials.

        Capability matching is delegated to the shared :class:`ModelQuery` in
        :mod:`core.models`. Most tasks use their explicit task-type tag; image
        understanding uses the request's actual modality contract instead:
        text and image input with text output. This method owns provider-side
        credential gating and multi-connection expansion.
        """

        targets: list[TaskModelTarget] = []
        for provider_id in self._providers.list_ids():
            provider = self._providers.get(provider_id)
            usable_connections = [
                connection
                for connection in provider.connections
                if self._credentials.is_usable(provider_id, f"{provider_id}:{connection.id}")
            ]
            if not usable_connections:
                continue

            # The Connection decides the wire, so a Provider with several
            # Connections always names it, even when only one is usable.
            multiple_connections = len(provider.connections) > 1
            model_query = (
                ModelQuery(
                    provider_id=provider_id,
                    input_modalities=("text", "image"),
                    output_modalities=("text",),
                )
                if task_type == TASK_IMAGE_UNDERSTANDING
                else ModelQuery(provider_id=provider_id, tasks=(task_type,))
            )
            routes = {
                connection.id: account_model_routes(
                    self._credentials, provider_id, f"{provider_id}:{connection.id}"
                )
                for connection in usable_connections
            }
            matches = []
            for _, model in self._models.query(model_query):
                if not model_supports_task(model, task_type):
                    continue
                connections = []
                for connection in usable_connections:
                    if (
                        not model.allows_connection(connection.id)
                        or routes[connection.id](model.model_id) is None
                    ):
                        continue
                    decision = None
                    if task_type == TASK_DECISION:
                        decision = self.decision_profile(
                            parse_task_model_target_id(
                                public_provider_target_id(
                                    provider_id, model.model_id, connection.id
                                )
                            )
                        )
                        if not decision.supported:
                            continue
                    connections.append((connection, decision))
                if connections:
                    matches.append((model, connections))
            name_counts = Counter(model.name for model, _ in matches)
            for model, connections in matches:
                # Providers may give a pinned version and its moving alias the
                # same name. Their wire ids distinguish the actual choices.
                model_label = model.model_id if name_counts[model.name] > 1 else model.name
                for connection, decision in connections:
                    connection_label = getattr(connection, "label", connection.id)
                    label = f"{provider.name} / {model_label}"
                    if multiple_connections:
                        label = f"{label} ({connection_label})"
                    facts = (
                        _decision_target_facts(decision)
                        if decision is not None
                        else _target_facts(
                            task_type, model.model_id, model=model, connection_id=connection.id
                        )
                    )
                    if model_has_zdr(provider, model.metadata):
                        facts["zdr"] = True
                    targets.append(
                        TaskModelTarget(
                            id=public_provider_target_id(
                                provider_id, model.model_id, connection.id
                            ),
                            kind="provider",
                            provider_id=provider_id,
                            model_id=model.model_id,
                            connection_id=f"{provider_id}:{connection.id}",
                            connection_label=connection_label,
                            label=label,
                            task_types=tuple(
                                dict.fromkeys((*model.capabilities.task_types, task_type))
                            ),
                            usable=True,
                            facts=facts,
                        )
                    )
        return targets

    def _local_task_targets(self, task_type: str) -> list[TaskModelTarget]:
        return [
            TaskModelTarget(
                id=descriptor.public_id,
                kind="local",
                label=descriptor.label,
                task_types=descriptor.task_types,
                usable=descriptor.can_execute(),
                metadata=descriptor.metadata or {},
                facts=_target_facts(
                    task_type,
                    descriptor.id,
                    engine_limit=(descriptor.metadata or {}).get("max_input_tokens"),
                ),
            )
            for descriptor in self._local_targets.list_for_task(task_type)
        ]


def _effective_options(
    schema: TaskModelOptionSchema, configured: Mapping[str, Any]
) -> tuple[TaskModelOptionSchema, JsonObject]:
    """Omit hidden and retired fields before resolving saved spellings and defaults."""
    active = schema.for_execution(configured)
    stored = {f.name: configured[f.name] for f in active.fields if f.name in configured}
    return active, {**active.default_options(), **active.resolve_voice_spelling(stored)}


def _validate_binding_options(schema: TaskModelOptionSchema, options: Mapping[str, Any]) -> None:
    try:
        if schema.task_type == TASK_TEXT_EMBEDDING:
            validate_text_embedding_options(
                options, provider_id=parse_task_model_target_id(schema.target).provider_id
            )
        validate_task_model_options(schema, options)
    except TaskModelOptionValidationError as error:
        raise TaskModelValidationError(str(error)) from error


def _decision_target_facts(profile: DecisionProfile) -> JsonObject:
    pricing = profile.pricing
    return {
        "question_types": ["yes_no", "choice", "score"],
        "max_input_tokens": profile.max_input_tokens,
        "max_questions": profile.max_questions,
        "max_choices": profile.max_choices,
        "max_levels": profile.max_levels,
        "input_price_per_million": pricing.rates.input if pricing is not None else None,
    }


def _target_facts(
    task_type: str,
    model_id: str,
    *,
    model: Any | None = None,
    connection_id: str = "",
    engine_limit: int | None = None,
) -> JsonObject:
    """Return the selection facts accessors show for one target of *task_type*.

    *model* is the Provider Model behind a provider target; a local target has
    none, costs nothing, and may declare its engine's own input limit
    (*engine_limit*), which then replaces the Model family's. Embedding
    facts cover local execution, the curated embedding profile, the input
    limit per text and the input price in USD per million tokens when known.
    """

    if task_type != TASK_TEXT_EMBEDDING:
        return {}
    profile = embedding_profile(model_id)
    pricing = getattr(model, "pricing", None)
    price = pricing.rates.input if pricing is not None else None
    return {
        "local": model is None or model_is_local(getattr(model, "metadata", None)),
        "multilingual": profile.multilingual,
        "recommended_rank": profile.recommended_rank,
        "note": profile.note,
        "max_input_tokens": engine_limit
        or profile.max_input_tokens
        or (model.context_window_for(connection_id) if model is not None else None),
        "input_price_per_million": 0.0 if model is None else price,
    }

"""Tests for the shared task binding resolver."""

from __future__ import annotations

import asyncio
import threading
from typing import Any, override

import pytest

from core.model_tasks import TaskModelBinding, TaskModelError
from core.model_tasks.task_execution import TaskBindingResolver
from core.utils.errors import TaskError
from tests.core.model_tasks.model_tasks_test_support import configured_task_target


class _StubConfigurationError(TaskError):
    pass


class _StubModelTasks:
    def __init__(self, binding: TaskModelBinding | None) -> None:
        self._binding = binding

    def binding_for(self, task_type: str) -> TaskModelBinding:
        if self._binding is None:
            raise TaskModelError(f"No task model configured for {task_type}")
        return self._binding

    validate_execution_target = staticmethod(configured_task_target)

    def options_with_defaults(self, binding: TaskModelBinding) -> dict[str, Any]:
        return {"merged": True, **dict(binding.options)}


@pytest.mark.asyncio
async def test_resolve_returns_binding_options_and_parsed_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    binding = TaskModelBinding(
        task_type="speech_to_text",
        target="openai/whisper-1::api-key",
        options={"language": "de"},
    )
    service = _StubModelTasks(binding)
    loop_thread = threading.get_ident()

    def validate_execution_target(binding: TaskModelBinding):
        assert threading.get_ident() != loop_thread
        return configured_task_target(binding)

    monkeypatch.setattr(service, "validate_execution_target", validate_execution_target)
    resolver = TaskBindingResolver(service, configuration_error=_StubConfigurationError)

    resolved_binding, options, target_ref = await resolver.resolve_async("speech_to_text")

    assert resolved_binding is binding
    assert options == {"merged": True, "language": "de"}
    assert target_ref.kind == "provider"
    assert target_ref.provider_id == "openai"
    assert target_ref.model_id == "whisper-1"


def test_resolve_wraps_missing_binding_as_configuration_error() -> None:
    resolver = TaskBindingResolver(
        _StubModelTasks(None), configuration_error=_StubConfigurationError
    )

    with pytest.raises(_StubConfigurationError):
        resolver.resolve("speech_to_text")


def test_parse_target_wraps_malformed_target_as_configuration_error() -> None:
    resolver = TaskBindingResolver(
        _StubModelTasks(None), configuration_error=_StubConfigurationError
    )

    with pytest.raises(_StubConfigurationError):
        resolver.parse_target("not a target")


@pytest.mark.parametrize(
    "change", ["credentials", "model", "capability", "connection", "account_catalog"]
)
def test_execution_rechecks_live_target_after_binding_was_saved(change: str, monkeypatch) -> None:
    from core.model_tasks import TASK_SPEECH_TO_TEXT, TaskModelService
    from tests.core.model_tasks.model_tasks_test_support import (
        _Credentials,
        _model,
        _Models,
        _provider,
        _Providers,
        _Storage,
    )

    provider = "opencode-zen"
    connection = f"{provider}:api-key"
    model = _model("transcribe", (TASK_SPEECH_TO_TEXT,), provider_id=provider)
    models = _Models([model])
    credentials = _Credentials({connection})
    allowed = {model.model_id}
    monkeypatch.setattr(
        credentials,
        "account_model_routes",
        lambda *_: lambda model_id: f"{connection}:work" if model_id in allowed else None,
        raising=False,
    )
    storage = _Storage()
    providers = _Providers([_provider(provider, "OpenCode Zen", [("api-key", "API Key")])])
    service = TaskModelService(providers, models, credentials, storage)
    target = f"{provider}/transcribe::api-key"
    service.update({TASK_SPEECH_TO_TEXT: {"target": target}})
    resolver = TaskBindingResolver(service, configuration_error=_StubConfigurationError)
    assert resolver.resolve(TASK_SPEECH_TO_TEXT)[2].connection_id == f"{connection}:work"
    assert [item.id for item in service.list_targets(TASK_SPEECH_TO_TEXT)] == [target]

    if change == "credentials":
        credentials._granted.clear()
    elif change == "account_catalog":
        allowed.clear()
    elif change == "model":
        models._models.clear()
    elif change == "capability":
        model.capabilities.task_types = ()
    else:
        model.allows_connection = lambda _connection: False

    assert service.binding_for(TASK_SPEECH_TO_TEXT).target == target
    assert service.list_targets(TASK_SPEECH_TO_TEXT) == []
    assert not service.binding_is_usable(TASK_SPEECH_TO_TEXT)
    with pytest.raises(_StubConfigurationError):
        resolver.resolve(TASK_SPEECH_TO_TEXT)


def test_schema_resolution_failure_is_a_task_configuration_error() -> None:
    class ChangedLocalTarget(_StubModelTasks):
        @override
        def options_with_defaults(self, binding: TaskModelBinding) -> dict[str, Any]:
            raise TaskModelError("Target no longer registered")

    binding = TaskModelBinding(task_type="speech_to_text", target="local/engine", options={})
    resolver = TaskBindingResolver(
        ChangedLocalTarget(binding), configuration_error=_StubConfigurationError
    )
    with pytest.raises(_StubConfigurationError):
        resolver.resolve("speech_to_text")


@pytest.mark.asyncio
async def test_catalog_voice_removal_skips_the_affected_binding_before_sending():
    from core.model_tasks import TASK_TEXT_TO_SPEECH, TaskModelService
    from tests.core.model_tasks.model_tasks_test_support import (
        _Credentials,
        _model,
        _Models,
        _Providers,
        _Storage,
    )

    task = TASK_TEXT_TO_SPEECH
    model = _model("voice", (task,), supported_voices=("selected",))
    backup = _model("backup", (task,), supported_voices=("backup",))
    service = TaskModelService(_Providers(), _Models([model, backup]), _Credentials(), _Storage())
    service.update(
        {task: {"target": "openrouter/voice::api-key", "options": {"voice": "selected"}}}
    )
    model.capabilities.supported_voices = ("new",)
    assert not service.binding_is_usable(task)

    service.update(
        {
            task: {
                "fallbacks": [
                    {"target": "openrouter/backup::api-key", "options": {"voice": "backup"}}
                ]
            }
        }
    )
    assert service.binding_is_usable(task)
    calls = []

    async def send(attempt):
        calls.append((attempt.target.model_id, attempt.options["voice"]))

    resolver = TaskBindingResolver(service, configuration_error=_StubConfigurationError)
    await resolver.execute(task, send)
    assert calls == [("backup", "backup")]


def test_missing_local_target_is_a_task_configuration_error() -> None:
    from core.model_tasks import TASK_SPEECH_TO_TEXT, TaskModelService
    from tests.core.model_tasks.model_tasks_test_support import (
        _Credentials,
        _Models,
        _Providers,
        _Storage,
    )

    service = TaskModelService(
        _Providers(),
        _Models([]),
        _Credentials(),
        _Storage({TASK_SPEECH_TO_TEXT: {"target": "local/missing", "options": {}}}),
    )
    resolver = TaskBindingResolver(service, configuration_error=_StubConfigurationError)

    assert not service.binding_is_usable(TASK_SPEECH_TO_TEXT)
    with pytest.raises(_StubConfigurationError):
        resolver.resolve(TASK_SPEECH_TO_TEXT)


def test_execution_rejects_disabled_connection_even_while_credential_remains() -> None:
    from pathlib import Path

    from core.model_tasks import TASK_SPEECH_TO_TEXT, TaskModelService
    from core.providers.credentials import ProviderCredentialResolver
    from core.providers.providers import ProviderRegistry
    from tests.core.model_tasks.model_tasks_test_support import _model, _Models, _Storage

    providers = ProviderRegistry.load(Path(__file__).resolve().parents[3] / "resources")
    enabled = {"openrouter:api-key": True}
    credentials = ProviderCredentialResolver(
        providers,
        process_env={"OPENROUTER_API_KEY": "test-key"},
        enabled_overrides_loader=lambda: enabled,
    )
    service = TaskModelService(
        providers, _Models([_model("transcribe", (TASK_SPEECH_TO_TEXT,))]), credentials, _Storage()
    )
    service.update({TASK_SPEECH_TO_TEXT: {"target": "openrouter/transcribe::api-key"}})
    resolver = TaskBindingResolver(service, configuration_error=_StubConfigurationError)
    resolver.resolve(TASK_SPEECH_TO_TEXT)
    enabled["openrouter:api-key"] = False
    assert credentials.has_credentials("openrouter", "openrouter:api-key")
    with pytest.raises(_StubConfigurationError):
        resolver.resolve(TASK_SPEECH_TO_TEXT)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["rate_limit", "quota", "network", "unavailable"])
async def test_fallbacks_use_their_options_and_remember_failed_routes(monkeypatch, failure):
    from core.model_tasks import task_execution
    from core.providers.errors import NetworkError, ProviderError, ProviderRateLimitError

    now = [0.0]
    monkeypatch.setattr(task_execution, "_clock", lambda: now[0])
    backup = TaskModelBinding("text_to_speech", "local/backup", {"voice": "backup"})
    primary = TaskModelBinding("text_to_speech", "local/primary", {"voice": "primary"}, (backup,))
    service = _StubModelTasks(primary)
    resolver = TaskBindingResolver(service, configuration_error=_StubConfigurationError)
    calls = []
    recovered = False

    async def execute(attempt):
        calls.append((attempt.target.local_id, attempt.options["voice"]))
        if attempt.target.local_id == "primary" and not recovered:
            if failure == "rate_limit":
                raise ProviderRateLimitError("busy")
            if failure == "unavailable":
                raise TaskModelError("removed")
            if failure == "quota":
                # Google's zero or daily quota: non-retryable, yet never processed.
                exhausted = ProviderError("quota exhausted", retryable=False)
                exhausted.status_code = 429
                raise exhausted
            raise NetworkError("unreachable")
        return attempt.options["voice"]

    assert await resolver.execute("text_to_speech", execute) == "backup"
    assert calls == [("primary", "primary")] * (2 if failure == "network" else 1) + [
        ("backup", "backup")
    ]
    calls.clear()
    assert await resolver.execute("text_to_speech", execute) == "backup"
    assert calls == [("backup", "backup")]
    assert service._binding is primary
    now[0] = 901
    recovered = True
    assert await resolver.execute("text_to_speech", execute) == "primary"


@pytest.mark.asyncio
@pytest.mark.parametrize("task", ["decision", "image_generation"])
async def test_route_probes_respect_the_earliest_provider_wait(monkeypatch, task):
    from core.model_tasks import task_execution
    from core.providers.errors import ProviderRateLimitError

    now = 0
    monkeypatch.setattr(task_execution, "_clock", lambda: now)
    bindings = tuple(TaskModelBinding(task, f"local/{name}") for name in ("first", "second"))
    resolver = TaskBindingResolver(
        _StubModelTasks(None), configuration_error=_StubConfigurationError
    )
    calls = []

    async def execute(attempt):
        name = attempt.target.local_id
        calls.append(name)
        if now < 60:
            error = ProviderRateLimitError()
            error.retry_after = 90 if name == "first" else 60
            raise error
        return name

    with pytest.raises(ProviderRateLimitError) as first:
        await resolver.execute(task, execute, bindings=bindings)
    assert first.value.attempts_made == 2
    for now in (1, 59):
        with pytest.raises(ProviderRateLimitError) as blocked:
            await resolver.execute(task, execute, bindings=bindings)
        assert blocked.value.retry_after == 60 - now
        assert blocked.value.attempts_made == 0
    now = 60
    assert await resolver.execute(task, execute, bindings=bindings) == "second"
    assert calls == ["first", "second", "second"]


@pytest.mark.asyncio
@pytest.mark.parametrize("wake,resolve", [(59, 0), (59, 1), (60, 0), (61, 0)])
async def test_retry_checks_actual_deadline_after_resolving(monkeypatch, wake, resolve):
    from core.model_tasks import task_execution
    from core.providers.errors import NetworkError

    now = 0
    calls = []
    task = "decision"
    service = _StubModelTasks(None)
    bindings = tuple(TaskModelBinding(task, f"local/{name}") for name in ("first", "second"))
    resolver = TaskBindingResolver(service, configuration_error=_StubConfigurationError)

    async def sleep(_delay):
        nonlocal now
        now = wake

    def validate(binding):
        nonlocal now
        if calls and binding == bindings[0]:
            assert now < 60
            now += resolve
        return configured_task_target(binding)

    monkeypatch.setattr(service, "validate_execution_target", validate)
    monkeypatch.setattr(task_execution, "_clock", lambda: now)
    monkeypatch.setattr(task_execution, "_sleep", sleep)

    async def execute(attempt):
        calls.append(attempt.target.local_id)
        if len(calls) == 1:
            raise NetworkError("temporary")

    await resolver.execute(task, execute, bindings=bindings)
    assert calls == ["first", "first" if wake + resolve < 60 else "second"]


@pytest.mark.asyncio
async def test_success_without_fallbacks_clears_only_the_recovered_route():
    from core.providers.errors import ProviderRateLimitError

    task = "text_to_speech"
    primary = TaskModelBinding(task, "p/m::key:work")
    backup = TaskModelBinding(task, "local/backup")
    resolver = TaskBindingResolver(
        _StubModelTasks(None), configuration_error=_StubConfigurationError
    )
    recovered = False

    async def execute(attempt):
        if not recovered and attempt.binding == primary:
            raise ProviderRateLimitError("busy")
        return attempt.binding

    assert await resolver.execute(task, execute, bindings=(primary, backup)) == backup
    recovered = True
    other_account = TaskModelBinding(task, "p/m::key:private")
    await resolver.execute(task, execute, bindings=(other_account,))
    assert await resolver.execute(task, execute, bindings=(primary, backup)) == backup
    same_route = TaskModelBinding(task, "p/m::p:key:work")
    await resolver.execute(task, execute, bindings=(same_route,))
    assert await resolver.execute(task, execute, bindings=(primary, backup)) == primary


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["missing", "incompatible"])
async def test_skipped_fallback_preserves_the_failed_request_and_attempt_count(monkeypatch, reason):
    from core.model_tasks.task_execution import TaskCandidateMismatchError
    from core.providers.errors import ProviderRateLimitError

    task = "image_generation"
    primary = TaskModelBinding(task, "local/primary")
    backup = TaskModelBinding(task, "local/backup")
    service = _StubModelTasks(None)

    def validate(binding):
        if binding == backup and reason == "missing":
            raise TaskModelError("removed")
        return configured_task_target(binding)

    monkeypatch.setattr(service, "validate_execution_target", validate)
    resolver = TaskBindingResolver(service, configuration_error=_StubConfigurationError)

    async def execute(attempt):
        if attempt.binding == primary:
            raise ProviderRateLimitError("busy")
        raise TaskCandidateMismatchError(ValueError("unsupported size"))

    with pytest.raises(ProviderRateLimitError) as caught:
        await resolver.execute(task, execute, bindings=(primary, backup))
    assert caught.value.attempts_made == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", ["ambiguous", "refused", "input", "cancelled", "sealed", "unexpected"]
)
async def test_fallback_never_replays_an_unsafe_or_unrelated_failure(failure):
    from core.providers.errors import (
        NetworkError,
        ProviderContentRefusedError,
        ProviderOutcomeUnknownError,
    )

    primary = TaskModelBinding(
        "text_to_speech", "local/primary", {}, (TaskModelBinding("text_to_speech", "local/backup"),)
    )
    resolver = TaskBindingResolver(
        _StubModelTasks(primary), configuration_error=_StubConfigurationError
    )
    calls = []

    async def execute(attempt):
        calls.append(attempt.target.local_id)
        if failure in {"ambiguous", "refused"} and len(calls) == 1:
            from core.providers.errors import ProviderRateLimitError

            raise ProviderRateLimitError("busy")
        if failure == "sealed":
            attempt.seal()
            raise NetworkError("stream lost")
        if failure == "cancelled":
            raise asyncio.CancelledError()
        if failure == "input":
            raise ValueError("bad input")
        if failure == "unexpected":
            raise RuntimeError("bug")
        cause = (
            ProviderOutcomeUnknownError("accepted", operation_key="test")
            if failure == "ambiguous"
            else ProviderContentRefusedError("refused")
        )
        try:
            raise cause
        except Exception as exc:
            raise NetworkError("outer wrapper") from exc

    expected = {
        "cancelled": asyncio.CancelledError,
        "input": ValueError,
        "unexpected": RuntimeError,
    }.get(failure, NetworkError)
    with pytest.raises(expected) as caught:
        await resolver.execute("text_to_speech", execute)
    if failure in {"ambiguous", "refused"}:
        assert calls == ["primary", "backup"]
        assert caught.value.attempts_made == 2
    else:
        assert calls == ["primary"]


@pytest.mark.asyncio
async def test_unusable_and_incompatible_candidates_do_not_block_later_candidates(monkeypatch):
    from core.model_tasks import task_execution
    from core.model_tasks.task_execution import TaskCandidateMismatchError
    from core.providers.errors import ProviderError, ProviderRateLimitError

    now = 0
    monkeypatch.setattr(task_execution, "_clock", lambda: now)
    bindings = tuple(
        TaskModelBinding("image_generation", f"local/{name}")
        for name in ("missing", "incompatible", "ready", "last")
    )
    primary = TaskModelBinding("image_generation", bindings[0].target, {}, bindings[1:])
    service = _StubModelTasks(primary)

    def validate(binding):
        if binding.target == "local/missing":
            raise TaskModelError("removed")
        return configured_task_target(binding)

    monkeypatch.setattr(service, "validate_execution_target", validate)
    resolver = TaskBindingResolver(service, configuration_error=_StubConfigurationError)
    calls = []

    async def execute(attempt):
        calls.append(attempt.target.local_id)
        if attempt.target.local_id == "incompatible" and now != 0:
            raise TaskCandidateMismatchError(ValueError("unsupported size"))
        if now in {0, 60}:
            error = ProviderError("quota", retryable=False)
            error.status_code = 429
            if now == 0 and attempt.target.local_id in {"ready", "last"}:
                error.retry_after = 60
            raise error
        return "image"

    with pytest.raises(ProviderError) as failed:
        await resolver.execute("image_generation", execute)
    assert failed.value.attempts_made == 3
    calls.clear()
    # All candidates are cooling down. Skip the missing one in preflight
    # and the incompatible one on execution without bypassing a Provider wait.
    assert resolver.resolve("image_generation")[2].local_id == "incompatible"
    now = 1
    with pytest.raises(ProviderRateLimitError) as blocked:
        await resolver.execute("image_generation", execute)
    assert blocked.value.retry_after == 59
    assert blocked.value.attempts_made == 0
    assert calls == ["incompatible"]
    # Only one eligible route may actually be probed.
    calls.clear()
    now = 60
    with pytest.raises(ProviderError) as probed:
        await resolver.execute("image_generation", execute)
    assert probed.value.attempts_made == 1
    assert calls == ["incompatible", "ready"]
    calls.clear()
    now = 61
    assert await resolver.execute("image_generation", execute) == "image"
    assert calls == ["incompatible", "last"]
    # Once every cooldown expires, normal fallback order applies again.
    calls.clear()
    now = 4000
    assert await resolver.execute("image_generation", execute) == "image"
    assert calls == ["incompatible", "ready"]
    assert resolver.resolve("image_generation")[2].local_id == "incompatible"


@pytest.mark.asyncio
async def test_route_recovery_can_overlap_a_cooldown_preflight(monkeypatch):
    from core.model_tasks import task_execution
    from core.providers.errors import ProviderError

    task_type = "text_to_speech"
    backup = TaskModelBinding(task_type, "local/backup")
    primary = TaskModelBinding(task_type, "local/primary", {}, (backup,))
    resolver = TaskBindingResolver(
        _StubModelTasks(primary), configuration_error=_StubConfigurationError
    )
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    selecting = asyncio.Event()
    recovered = threading.Event()

    def clock():
        if threading.get_ident() != loop_thread:
            loop.call_soon_threadsafe(selecting.set)
            assert recovered.wait(timeout=2)
        return 0.0

    async def reject(_attempt):
        error = ProviderError("quota exhausted", retryable=False)
        error.status_code = 429
        raise error

    monkeypatch.setattr(task_execution, "_clock", clock)
    with pytest.raises(ProviderError) as caught:
        await resolver.execute(task_type, reject)
    assert caught.value.attempts_made == 2

    async def recover(attempt):
        await selecting.wait()
        return attempt.target.local_id

    preflight = asyncio.create_task(resolver.resolve_async(task_type))
    try:
        assert await resolver.execute(task_type, recover) == "primary"
    finally:
        recovered.set()

    assert (await preflight)[2].local_id == "primary"

"""Shared binding-resolution plumbing for task execution services.

Every task execution service starts a request the
same way: resolve the configured binding for its task type, merge stored
options over the backend schema defaults, and parse the target id — mapping
every ``TaskModelError`` to the task's own configuration-error class.
:class:`TaskBindingResolver` owns that sequence once.
"""

from __future__ import annotations

import asyncio
import json
import math
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Literal, TypedDict

from core.debug import DebugContext
from core.model_tasks._live_wire import TurnUsage
from core.model_tasks.embeddings_providers import EmbeddingUsage, parse_embedding_usage
from core.model_tasks.model_tasks import (
    TaskModelBinding,
    TaskModelError,
    TaskModelTargetRef,
    parse_task_model_target_id,
)
from core.providers._opencode_usage import opencode_usage
from core.providers.errors import NetworkError, ProviderError, ProviderRateLimitError
from core.usage import (
    UsageRecorder,
    discard_inconsistent_token_subsets,
    normalize_request_usage,
    request_token_count,
)
from core.utils.errors import ConfigError, FailureClass, TaskError, VBotError
from core.utils.logging import get_logger
from core.utils.retry import caller_owns_retries, compute_retry_delay
from core.utils.workers import BoundedWorkerPool

JsonObject = dict[str, Any]
TASK_BINDING_WORKERS = BoundedWorkerPool(name="task-binding", max_workers=4)
_LOGGER = get_logger("model_tasks.recovery")
_sleep = asyncio.sleep
_clock = time.monotonic


@dataclass
class TaskAttempt:
    """One resolved execution. Seal it as soon as output or a job escapes."""

    binding: TaskModelBinding
    options: JsonObject
    target: TaskModelTargetRef
    sealed: bool = False

    def seal(self) -> None:
        self.sealed = True


class TaskCandidateMismatchError(Exception):
    """A candidate cannot honor this call, before any request was sent."""

    def __init__(self, error: Exception) -> None:
        self.error = error
        super().__init__(str(error))


def _explicit_causes(error: BaseException) -> list[BaseException]:
    causes: list[BaseException] = []
    current: BaseException | None = error
    while current is not None and current not in causes:
        causes.append(current)
        current = current.__cause__
    return causes


def _provider_error(causes: list[BaseException]) -> ProviderError | NetworkError | None:
    return next(
        (cause for cause in causes if isinstance(cause, (ProviderError, NetworkError))), None
    )


def _recoverable(causes: list[BaseException]) -> tuple[bool, BaseException]:
    """Inspect explicit causes; a wrapper must not erase an unsafe outcome."""
    from core.model_tasks._speech_context import LocalSpeechError

    if any(
        getattr(cause, "failure_class", None) in {"refused", "outcome_unknown"}
        or getattr(cause, "code", None) in {"generation_refused", "provider_outcome_unknown"}
        for cause in causes
    ):
        return False, causes[0]
    for cause in reversed(causes):
        if isinstance(cause, ProviderError):
            return (
                bool(cause.retryable)
                or cause.failure_class in {"auth", "usage_limit"}
                # A 429 is never processed, even when the quota will not recover soon.
                or cause.status_code in {401, 402, 403, 404, 429}
            ), cause
        if isinstance(cause, NetworkError | ConfigError | TaskModelError | LocalSpeechError):
            return True, cause
    return False, causes[0]


@dataclass(frozen=True)
class TaskUsageContext:
    """Optional caller identity; never enters a task's Model request."""

    agent_id: str | None = None
    project_id: str | None = None
    session_id: str | None = None
    run_id: str | None = None
    owner_name: str | None = None
    group_id: str | None = None


class _TaskUsageScope(TypedDict):
    agent_id: str | None
    session_id: str | None
    run_id: str | None
    project_id: str | None
    owner_name: str | None
    group_id: str | None


def task_debug_context(
    context: TaskUsageContext | None,
    target: TaskModelTargetRef,
    *,
    streaming: bool = False,
) -> DebugContext | None:
    """Return the debug-trace context for a task request made for a Run, else None."""

    if context is None or not context.run_id:
        return None
    return DebugContext(
        run_id=context.run_id,
        agent_id=context.agent_id or "",
        session_id=context.session_id or "",
        provider_id=target.provider_id,
        connection_id=target.connection_id,
        model_id=target.model_id,
        streaming=streaming,
        iteration_number=0,
    )


class TaskUsage:
    """Account for actual task requests without retaining their inputs or results.

    A provider client starts an entry inside each POST attempt. Subsequent GETs
    may enrich that entry (for example a completed Video job), but never count
    as another Model request. Local inference and Adapter-based tasks use the
    same lifecycle explicitly.
    """

    def __init__(
        self,
        recorder: UsageRecorder | None,
        kind: str,
        target: TaskModelTargetRef,
        *,
        agent_id: str | None = None,
        session_id: str | None = None,
        run_id: str | None = None,
        project_id: str | None = None,
        context: TaskUsageContext | None = None,
    ) -> None:
        self._recorder = recorder
        self._kind = kind
        self._target = target
        self._context: _TaskUsageScope = {
            "agent_id": context.agent_id if context is not None else agent_id,
            "session_id": context.session_id if context is not None else session_id,
            "run_id": context.run_id if context is not None else run_id,
            "project_id": context.project_id if context is not None else project_id,
            "owner_name": context.owner_name if context is not None else None,
            "group_id": context.group_id if context is not None else None,
        }
        self._latest_call_id = ""

    @property
    def latest_call_id(self) -> str | None:
        """The last observed POST attempt's durable Usage id, if recorded."""
        return self._latest_call_id or None

    async def start(self) -> str:
        if self._recorder is None:
            return ""
        target = self._target
        self._latest_call_id = await self._recorder.start(
            model=(
                target.target
                if target.kind == "local"
                else f"{target.provider_id}/{target.model_id}"
            ),
            kind=self._kind,
            connection_id=target.connection_id or None,
            **self._context,
        )
        return self._latest_call_id

    async def finish(
        self,
        call_id: str,
        *,
        usage: Mapping[str, Any] | None = None,
        result: Any = None,
        status: Literal["completed", "failed", "cancelled"] = "completed",
        failure: BaseException | FailureClass | None = None,
    ) -> None:
        if self._recorder is None or not call_id:
            return
        normalized = _task_usage_fields(usage)
        result_usage = (
            result.get("usage") if isinstance(result, Mapping) else getattr(result, "usage", None)
        )
        if self._kind == "text_embedding" and result_usage is None:
            # Failed HTTP attempts and rejected vectors have no parsed result,
            # but the wire may still report the same counters and charge.
            result_usage = parse_embedding_usage(usage)
        if isinstance(result_usage, EmbeddingUsage):
            # Only the embedding parser checks counters against the reported
            # total. Keep independent cost metadata from the raw report.
            normalized.pop("input_tokens", None)
            normalized.pop("output_tokens", None)
        # Subscription image results distinguish the image Model from the
        # Responses carrier. These are separate Models, never additive fields.
        if isinstance(result_usage, Mapping) and isinstance(result_usage.get("image_gen"), Mapping):
            result_usage = result_usage["image_gen"]
        normalized.update(_task_usage_fields(result_usage))
        if not (_is_usage_sum(usage) or _is_usage_sum(result_usage)):
            discard_inconsistent_token_subsets(normalized)
        await self._recorder.finish(call_id, normalized or None, status=status, failure=failure)

    async def update(self, call_id: str, usage: Mapping[str, Any] | None) -> None:
        if self._recorder is not None and call_id:
            normalized = task_usage(usage)
            if normalized:
                await self._recorder.update(call_id, normalized)

    async def update_latest(self, usage: Mapping[str, Any] | None) -> None:
        await self.update(self._latest_call_id, usage)

    async def related(
        self,
        model_id: str,
        usage: Mapping[str, Any] | None,
        *,
        failure: BaseException | None = None,
    ) -> None:
        """Retain independently reported carrier work under its actual Model."""
        if self._recorder is None or not usage:
            return
        call_id = await self._recorder.start(
            model=f"{self._target.provider_id}/{model_id}",
            kind=self._kind,
            connection_id=self._target.connection_id or None,
            **self._context,
        )
        await self._recorder.finish(
            call_id,
            task_usage(usage) or None,
            status="failed" if failure is not None else "completed",
            failure=failure,
        )

    @asynccontextmanager
    async def attempt(self, reported: Mapping[str, Any] | None = None) -> AsyncIterator[str]:
        """Record one attempt; *reported* holds Usage the caller saw so far.

        The attempt finishes with whatever *reported* holds when it ends, so a
        failed or cancelled request keeps the consumption reported before it.
        """
        call_id = await self.start()
        status: Literal["completed", "failed", "cancelled"] = "completed"
        failure: BaseException | None = None
        try:
            yield call_id
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        except BaseException as exc:
            status = "failed"
            failure = exc
            raise
        finally:
            await self.finish(call_id, usage=reported, status=status, failure=failure)


def _is_usage_sum(usage: Any) -> bool:
    # Different turns or repaired attempts may omit different measurements.
    return isinstance(usage, TurnUsage) or (
        isinstance(usage, Mapping) and "last_request_usage" in usage
    )


def task_usage(usage: Any) -> JsonObject:
    """Reconcile an individual task's token shares after resolving wire aliases."""
    result = _task_usage_fields(usage)
    if not _is_usage_sum(usage):
        discard_inconsistent_token_subsets(result)
    return result


def _task_usage_fields(usage: Any) -> JsonObject:
    """Project already reported task counters onto canonical Usage fields.

    The task wires use either canonical input/output names or the established
    OpenAI-compatible prompt/completion names. Unknown units and missing
    counters stay absent; no text-token estimate is applied to media tasks.
    """
    if isinstance(usage, EmbeddingUsage):
        normalized: JsonObject = {}
        if usage.input_token_reports:
            normalized["input_tokens"] = usage.input_tokens
        if usage.token_reports:
            normalized["output_tokens"] = 0
        if usage.cost_reports:
            normalized["reported_cost_usd"] = usage.cost
        return normalized
    if not isinstance(usage, Mapping):
        return {}
    result: JsonObject = {
        name: usage[name]
        for name in (
            "input_tokens",
            "output_tokens",
            "reasoning_tokens",
            "cache_read_tokens",
            "cache_write_tokens",
            "estimated",
            "input_tokens_estimated",
            "output_tokens_estimated",
            "reported_cost_usd",
        )
        if name in usage
    }
    if isinstance(usage, TurnUsage):
        for name in ("unclassified_tokens", "incomplete_token_usage"):
            if name in usage:
                result[name] = usage[name]
    parts = usage.get("request_token_parts", {}) if isinstance(usage, TurnUsage) else {}
    evidence = {key: parts[key] for key in result if key in parts}
    for canonical, wire in (
        ("input_tokens", "prompt_tokens"),
        ("output_tokens", "completion_tokens"),
    ):
        if wire in usage and (
            canonical not in result
            or (canonical not in evidence and request_token_count(result[canonical]) is None)
        ):
            result[canonical] = usage[wire]
            if wire in parts:
                evidence[canonical] = parts[wire]
    if evidence:
        result["request_token_parts"] = evidence
    if "reported_cost_usd" not in result and isinstance(usage.get("cost"), (int, float, str)):
        result["reported_cost_usd"] = usage["cost"]
    if isinstance(usage.get("cost"), Mapping):
        result["cost"] = dict(usage["cost"])
    result.update(opencode_usage(usage))
    return normalize_request_usage(result)


@dataclass(frozen=True)
class _RouteFailure:
    probe_at: float = 0
    pause: float = 0
    retry_at: float = 0


class TaskBindingResolver:
    """Resolve one task type to its (binding, options, target) triple."""

    def __init__(
        self,
        model_tasks: Any,
        *,
        configuration_error: type[TaskError],
        throttled_error: Callable[[str], TaskError] | None = None,
    ) -> None:
        self._model_tasks = model_tasks
        self._configuration_error = configuration_error
        self._throttled_error = throttled_error
        self._failures: dict[str, _RouteFailure] = {}

    async def execute[T](
        self,
        task_type: str,
        operation: Callable[[TaskAttempt], Awaitable[T]],
        *,
        bindings: tuple[TaskModelBinding, ...] | None = None,
        validate_waiting: Callable[[TaskAttempt], object] | None = None,
    ) -> T:
        """Run one task against its configured chain, without nested HTTP retries.

        Every candidate keeps its own options and Usage. Cancellation, invalid
        input, refusals, ambiguous outcomes and sealed attempts never replay.
        A settings snapshot applies for the whole operation. An optional local
        check rejects incompatible candidates even when a wait prevents sending.
        """
        if bindings is None:
            primary = await TASK_BINDING_WORKERS.run(self.binding_for, task_type)
            bindings = (primary, *getattr(primary, "fallbacks", ()))
        if len(bindings) == 1:
            resolved = await TASK_BINDING_WORKERS.run(self.resolve_binding, bindings[0])
            try:
                single = TaskAttempt(*resolved)
                if self._failures:
                    self._check_wait(self._route_key(bindings[0]), single, validate_waiting)
                result = await operation(single)
            except TaskCandidateMismatchError as exc:
                raise exc.error from exc
            except TaskError as exc:
                # Domain-specific refusals and unknown outcomes keep the wire's count
                # even though repeating either kind of request is unsafe.
                if provider := _provider_error(_explicit_causes(exc)):
                    count = provider.attempts_made
                    if isinstance(count, int) and not isinstance(count, bool) and count > 0:
                        exc.attempts_made = count
                raise
            # The same route may have failed while fallbacks were configured.
            if self._failures:
                self._mark_recovered(self._route_key(bindings[0]), task_type, 0)
            return result
        candidates, ready_count = self._candidates(bindings)
        last_failure: Exception | None = None
        last_skipped: Exception | None = None
        blocked = False
        provider_attempts = 0
        for index, (binding, key) in enumerate(candidates):
            probe_only = index >= ready_count
            if probe_only and (last_failure is not None or blocked):
                break
            incompatible = False
            follows = index + 1 < ready_count
            speech = task_type in {"speech_to_text", "text_to_speech", "live_voice"}
            attempts = (2 if follows else 3) if speech else (3 if follows else 4)
            if self._failures.get(key, _RouteFailure()).pause:
                attempts = min(attempts, 2)
            deadline = _clock() + (15 if speech else 60)
            for number in range(attempts):
                if number and _clock() >= deadline:
                    break
                attempt = None
                try:
                    resolved = await TASK_BINDING_WORKERS.run(self.resolve_binding, binding)
                    # Both the timer and worker may complete late. Another call
                    # can also have learned of a longer wait while we yielded.
                    if number and _clock() >= deadline:
                        break
                    candidate = TaskAttempt(*resolved)
                    try:
                        self._check_wait(key, candidate, validate_waiting)
                    except (ProviderRateLimitError, TaskError) as exc:
                        blocked = True
                        last_skipped = exc
                        incompatible = True
                        break
                    attempt = candidate
                    with caller_owns_retries():
                        result = await operation(attempt)
                    self._mark_recovered(key, task_type, index)
                    return result
                except TaskCandidateMismatchError as exc:
                    last_skipped = exc.error
                    incompatible = True
                    break
                except Exception as exc:
                    causes = _explicit_causes(exc)
                    if _provider_error(causes) is not None and isinstance(exc, VBotError):
                        # Nested wire retries are disabled. Count each failed Provider
                        # attempt, including a final refusal or unknown outcome.
                        provider_attempts += 1
                        exc.attempts_made = provider_attempts
                    allowed, cause = _recoverable(causes)
                    if (attempt is not None and attempt.sealed) or not allowed:
                        raise
                    if attempt is None:
                        last_skipped = exc
                    else:
                        last_failure = exc
                    retryable = bool(getattr(cause, "retryable", False))
                    wait = getattr(cause, "retry_after", None)
                    if wait is not None and wait > 0 and math.isfinite(wait):
                        state = self._failures.get(key, _RouteFailure())
                        self._remember(
                            key,
                            _RouteFailure(
                                state.probe_at, state.pause, max(state.retry_at, _clock() + wait)
                            ),
                        )
                    if (
                        not retryable
                        or (follows and isinstance(cause, ProviderRateLimitError))
                        or number + 1 == attempts
                    ):
                        break
                    delay, _ = compute_retry_delay(number, retry_after=wait)
                    if _clock() + delay >= deadline:
                        break
                    _LOGGER.debug(
                        "Task Model retry scheduled (task=%s candidate=%s attempt=%s)",
                        task_type,
                        index,
                        number + 2,
                    )
                    await _sleep(delay)
            if incompatible:
                continue
            state = self._failures.get(key, _RouteFailure())
            pause = min(state.pause * 2, 3600) if state.pause else 900
            if not state.pause:
                _LOGGER.warning(
                    "Task Model route unavailable (task=%s candidate=%s)", task_type, index
                )
            self._remember(key, _RouteFailure(_clock() + pause, pause, state.retry_at))
        # A skipped fallback says nothing about a request already attempted.
        if last_failure is not None:
            raise last_failure
        assert last_skipped is not None
        raise last_skipped

    def _remember(self, key: str, state: _RouteFailure) -> None:
        self._failures[key] = state
        # Bound process-local history across configuration edits.
        while len(self._failures) > 128:
            self._failures.pop(next(iter(self._failures)))

    def _check_wait(
        self,
        key: str,
        attempt: TaskAttempt,
        validate_waiting: Callable[[TaskAttempt], object] | None,
    ) -> None:
        state = self._failures.get(key)
        if state is None or (wait := state.retry_at - _clock()) <= 0:
            return
        if validate_waiting is not None:
            validate_waiting(attempt)
        seconds = math.ceil(wait)
        unit = "second" if seconds == 1 else "seconds"
        error = ProviderRateLimitError(
            f"Nothing was sent. Requests are limited for another {seconds} {unit}."
        )
        error.retry_after = wait
        error.attempts_made = 0
        if self._throttled_error is None:
            raise error
        failure = self._throttled_error(str(error))
        failure.retryable = True
        failure.attempts_made = 0
        raise failure from error

    def _mark_recovered(self, key: str, task_type: str, index: int) -> None:
        state = self._failures.get(key)
        if state is None or state.retry_at > _clock():
            return
        del self._failures[key]
        if state.pause:
            _LOGGER.info("Task Model route recovered (task=%s candidate=%s)", task_type, index)

    def resolve_binding(
        self, binding: TaskModelBinding
    ) -> tuple[TaskModelBinding, JsonObject, TaskModelTargetRef]:
        try:
            target = self._model_tasks.validate_execution_target(binding)
            options = self._model_tasks.options_with_defaults(binding)
            return binding, options, target
        except TaskModelError as exc:
            raise self._configuration_error(str(exc)) from exc

    def _route_key(self, binding: TaskModelBinding) -> str:
        try:
            identity = self.parse_target(binding.target).identity
        except TaskError:
            identity = (binding.target,)
        return json.dumps(
            [getattr(binding, "task_type", ""), identity, dict(binding.options)], sort_keys=True
        )

    def _candidates(
        self, bindings: tuple[TaskModelBinding, ...]
    ) -> tuple[list[tuple[TaskModelBinding, str]], int]:
        """Prefer ready routes, retaining one probe if none can handle this call."""
        failures = self._failures.copy()
        now = _clock()
        ready = []
        cooling = []
        for binding in bindings:
            key = self._route_key(binding)
            state = failures.get(key)
            if state is None or max(state.probe_at, state.retry_at) <= now:
                ready.append((binding, key))
            else:
                cooling.append((binding, key))
        # A missing or incompatible route cannot take the one allowed probe.
        # Order every candidate so preflight and execution can skip such routes
        # and still encounter the shortest Provider wait first.
        cooling.sort(
            key=lambda item: (max(now, failures[item[1]].retry_at), failures[item[1]].probe_at)
        )
        return ready + cooling, len(ready)

    def resolve(
        self, task_type: str, *, validate: Callable[[TaskAttempt], object] | None = None
    ) -> tuple[TaskModelBinding, JsonObject, TaskModelTargetRef]:
        """Select a ready candidate, including the owning service's preflight."""
        primary = self.binding_for(task_type)
        last: TaskError | None = None
        candidates, _ = self._candidates((primary, *getattr(primary, "fallbacks", ())))
        for binding, _key in candidates:
            try:
                resolved = self.resolve_binding(binding)
                if validate is not None:
                    validate(TaskAttempt(*resolved))
                return resolved
            except TaskError as exc:
                last = exc
        assert last is not None
        raise last

    async def resolve_async(
        self, task_type: str, *, validate: Callable[[TaskAttempt], Awaitable[object]] | None = None
    ) -> tuple[TaskModelBinding, JsonObject, TaskModelTargetRef]:
        """Resolve current Settings and credential gates off the Event Loop."""
        if validate is None:
            return await TASK_BINDING_WORKERS.run(self.resolve, task_type)
        primary = await TASK_BINDING_WORKERS.run(self.binding_for, task_type)
        last: TaskError | None = None
        candidates, _ = self._candidates((primary, *getattr(primary, "fallbacks", ())))
        for binding, _key in candidates:
            try:
                resolved = await TASK_BINDING_WORKERS.run(self.resolve_binding, binding)
                await validate(TaskAttempt(*resolved))
                return resolved
            except TaskError as exc:
                last = exc
        assert last is not None
        raise last

    def binding_for(self, task_type: str) -> TaskModelBinding:
        try:
            return self._model_tasks.binding_for(task_type)  # type: ignore[no-any-return]
        except TaskModelError as exc:
            raise self._configuration_error(str(exc)) from exc

    def parse_target(self, target: str) -> TaskModelTargetRef:
        try:
            return parse_task_model_target_id(target)
        except TaskModelError as exc:
            raise self._configuration_error(str(exc)) from exc

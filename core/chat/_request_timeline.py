"""The phases of one Model request until its first output."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from time import perf_counter
from typing import TYPE_CHECKING, Any

from core.chat._output_speed import OutputTimer
from core.chat.request_runner import RebuildImageUploadError
from core.performance import count, record_request_wait, record_span
from core.providers.errors import (
    ProviderContextOverflowError,
    ProviderImageLimitError,
    ProviderRequestTooLargeError,
)
from core.utils.retry import TransportObserver, TransportPhase

if TYPE_CHECKING:
    from core.runs import Run

_SENDING_PHASES = frozenset({"http_prepare_upload", "http_upload", "websocket_send"})


class RequestTimeline:
    """Measure one Model step's dispatches and report its wait for the first output.

    It lasts from the start of the request build through every retry. All times
    are ``perf_counter`` values; only ids, sizes and durations are kept.
    """

    def __init__(
        self,
        run: Run,
        *,
        track: str,
        iteration: int,
        model: str,
        started: float,
        keep_traces: Callable[[int], list[str]],
    ) -> None:
        self._run = run
        self._track = track
        self._args = {"run_id": run.id, "iteration": iteration}
        self._model = model
        self._started = started
        self._keep_traces = keep_traces
        self._has_images = False
        self._timer: OutputTimer | None = None
        self._first_sent: float | None = None
        self._attempts = 0
        self._dispatches = 0
        self._payload: dict[str, int | str] = {}
        self._uploaded: float | None = None
        self._replied: float | None = None
        self._provider_times: dict[str, float] = {}

    @contextmanager
    def sending(self, *, has_images: bool) -> Iterator[None]:
        """Cover one send; a rejection that Chat answers with a new request goes on."""
        self._has_images = has_images
        try:
            yield
        except RebuildImageUploadError:
            # Nothing was sent: this attempt was still preparing the request.
            self._timer = None
            self._attempts -= 1
            raise
        except (
            ProviderContextOverflowError,
            ProviderImageLimitError,
            ProviderRequestTooLargeError,
        ):
            raise
        except BaseException:
            self.finish({})
            raise

    def attempt(self) -> OutputTimer:
        """Begin another attempt and return its timer."""
        self._keep_first_sent()
        self._attempts += 1
        self._timer = OutputTimer()
        self._uploaded = self._replied = None
        self._provider_times = {}
        return self._timer

    def dispatched(self, payload: dict[str, int | str]) -> TransportObserver:
        """Count one physical dispatch and return the observer of its transport phases."""
        count(
            "provider.image_request" if self._has_images else "provider.request_without_images",
            track=self._track,
            args={**self._args, **payload},
        )
        self._dispatches += 1
        self._payload = payload
        self._uploaded = self._replied = None

        def observe(phase: TransportPhase, started: float, ended: float) -> None:
            record_span(
                f"provider.{phase}", started, ended=ended, track=self._track, args=self._args
            )
            if phase in _SENDING_PHASES:
                self._uploaded = ended
            else:
                self._uploaded, self._replied = started, ended

        return observe

    def provider_times(self, times: dict[str, float]) -> None:
        """Keep what the Provider reports about its own work on the whole answer."""
        self._provider_times = times

    def finish(self, tokens: Mapping[str, int]) -> None:
        """Report the wait; ``tokens`` are the answer's measured input counters."""
        timer = self._timer
        if timer is None:
            return
        self._keep_first_sent()
        first_output = timer.first_output_at
        ended = perf_counter() if first_output is None else first_output
        started = timer.model_started_at
        waited_ms = (ended - self._started) * 1000.0
        if first_output is not None and timer.sent_at is not None:
            # The same wait as ``first_token_ms`` in the answer's Usage.
            record_span(
                "provider.first_output",
                timer.sent_at,
                ended=first_output,
                track=self._track,
                name="first output",
                args=self._args,
                source=self._model,
            )
            if started is not None:
                record_span(
                    "provider.hidden_work",
                    started,
                    ended=first_output,
                    track=self._track,
                    name="hidden work",
                    args=self._args,
                    source=self._model,
                )

        def describe() -> dict[str, Any]:
            return {
                "started_at": (
                    datetime.now(UTC) - timedelta(seconds=perf_counter() - self._started)
                ).isoformat(),
                "session": self._track,
                **self._args,
                "cancelled": self._run.cancel_requested,
                "attempts": max(self._attempts, self._dispatches),
                **self._phases(timer.sent_at, started, ended),
                **self._payload,
                **{f"provider_{name}": ms for name, ms in self._provider_times.items()},
                **tokens,
                "trace_ids": self._keep_traces(round(waited_ms)),
            }

        record_request_wait(
            self._model, waited_ms, answered=first_output is not None, describe=describe
        )

    def _keep_first_sent(self) -> None:
        if self._first_sent is None and self._timer is not None:
            self._first_sent = self._timer.first_sent_at

    def _phases(
        self, sent: float | None, started: float | None, ended: float
    ) -> dict[str, float | None]:
        """Split the wait at its known moments; an unobserved phase is ``None``.

        The time after an unobserved moment belongs to the next known phase,
        so the phases always add up to the wait.
        """
        phases: dict[str, float | None] = {}
        previous = self._started
        for name, moment in (
            ("prepare_ms", self._first_sent),
            ("retry_ms", sent),
            ("send_ms", self._uploaded),
            ("reply_ms", self._replied),
            ("start_ms", started),
            ("output_ms", ended),
        ):
            if moment is None:
                phases[name] = None
                continue
            moment = min(max(moment, previous), ended)
            phases[name] = round((moment - previous) * 1000.0, 1)
            previous = moment
        return phases

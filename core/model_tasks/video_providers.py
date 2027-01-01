"""Wire client for the ``video_generation`` Task Model.

Two routes share one job contract (submit once, poll until the job ends,
collect its video, never resubmit): OpenRouter's ``POST /videos`` jobs with a
separate content download, and Google's Interactions API, where Gemini Omni
runs as a background interaction whose finished state carries the video inline.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import io
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, TypeGuard, override
from urllib.parse import quote

import httpx

from core.attachments import sniff_media_type
from core.model_tasks.image_types import ImageInput
from core.model_tasks.video_types import VideoGenerationResult
from core.providers._gemini_wire import _normalize_gemini_usage
from core.providers.errors import (
    ProviderContentRefusedError,
    ProviderError,
    ProviderOutcomeUnknownError,
    ProviderUsageLimitError,
)
from core.providers.http import decode_response_json
from core.providers.task_client import (
    NON_IDEMPOTENT_TASK_REQUEST_RETRY_POLICY,
    ProviderTaskClient,
    TaskRequestRetryPolicy,
    content_refusal_in,
    is_omittable_option,
    merge_extra_options,
)
from core.utils.errors import ConfigError, VBotError
from core.utils.logging import get_logger
from core.utils.retry import caller_owns_retries
from core.utils.surrogates import replace_lone_surrogates
from core.utils.workers import BoundedWorkerPool, cancel_and_wait

JsonObject = dict[str, Any]
VIDEO_CREATE_ENDPOINT = "/videos"
GOOGLE_INTERACTIONS_ENDPOINT = "/interactions"
VIDEO_REQUEST_TIMEOUT_SECONDS = 60.0
VIDEO_POLL_TIMEOUT_SECONDS = 20 * 60.0
VIDEO_POLL_INTERVAL_SECONDS = 10.0
_TERMINAL_FAILURE_STATUSES = frozenset({"failed", "cancelled", "expired"})
# Interaction states (Interactions API reference, read 2026-11-17). An
# ``incomplete`` interaction ended early but may still hold a video; the
# ``requires_*`` states wait for client input a video request never gives.
_GOOGLE_DONE_STATUSES = frozenset({"completed", "incomplete"})
_GOOGLE_FAILURE_STATUSES = frozenset(
    {"failed", "cancelled", "requires_action", "requires_continuation"}
)
# Google documents 503 UNAVAILABLE as an overloaded service to retry with
# backoff, so it proves no interaction was created; every other ambiguous
# failure may follow a billed video.
_GOOGLE_VIDEO_RETRY_POLICY = TaskRequestRetryPolicy(
    replay_safe=False,
    verified_safe_retry_status_codes=frozenset({503}),
)
# Interpolating between a first and a last frame is limited to 10-second clips.
GOOGLE_FRAME_PAIR_MAX_SECONDS = 10
_MAX_REASON_CHARS = 500
_LOGGER = get_logger("video.providers")
_VIDEO_CONTENT_WORKERS = BoundedWorkerPool(name="video-content", max_workers=2)
_sleep = asyncio.sleep

#: Takes over the polling of a job whose caller was cancelled; see ``generate``.
type CancelledJobHandler = Callable[[str, asyncio.Task[JsonObject]], None]


class VideoJobEndedError(ProviderError):
    """The Provider confirms a submitted job ended without a video."""


class VideoJobUnfinishedError(ProviderOutcomeUnknownError):
    """A submitted Video job whose result vBot could not collect.

    The job keeps running at the provider and is billed when it finishes, so
    submitting the same request again would pay twice.
    """

    def __init__(self, job_id: str, reason: str) -> None:
        self.job_id = job_id
        self.reason = reason
        super().__init__(f"video job {job_id}: {reason}", operation_key=job_id)


class VideoJobUncollectableError(VideoJobUnfinishedError):
    """An unusable stored id or unreadable inline data prevents collection."""


@dataclass(frozen=True, slots=True)
class _JobWire:
    """How one route reads a submitted job: its status path, parser and end states."""

    status_path: str
    parse: Callable[[httpx.Response], JsonObject]
    done: frozenset[str]
    failure: Callable[[Mapping[str, Any]], ProviderError | None]


class ProviderVideoClient(ProviderTaskClient):
    """Execute a Video job: OpenRouter ``/videos`` or a Google background interaction."""

    async def generate(
        self,
        prompt: str,
        *,
        options: JsonObject,
        frame_images: Sequence[tuple[str, ImageInput]] = (),
        poll_timeout: float = VIDEO_POLL_TIMEOUT_SECONDS,
        poll_interval: float | None = None,
        on_cancelled_job: CancelledJobHandler | None = None,
        accepted: Callable[[str, str], Awaitable[None]] | None = None,
        cancel_at_provider: Callable[[], bool] | None = None,
        ended_without_video: Callable[[], Awaitable[None]] | None = None,
    ) -> VideoGenerationResult:
        """Submit one job, wait for it, and collect its video.

        OpenRouter offers no way to cancel a submitted job: it keeps running and
        is billed when it finishes. A cancellation while the job is polled
        therefore hands the still-running poll to ``on_cancelled_job``, whose
        owner can await it so the poll's reported cost reaches the Usage
        observer; without a handler the poll stops with the caller. A Google
        interaction is first asked to cancel at Google, and the handed-over
        task then follows it to its end the same way.
        """

        google = self._provider.adapter == "google"
        if google:
            job = _GOOGLE_JOB
            job_id, created = await self.post_and_parse(
                GOOGLE_INTERACTIONS_ENDPOINT,
                timeout=VIDEO_REQUEST_TIMEOUT_SECONDS,
                json=_google_video_payload(
                    self._model_id, prompt, options=options, frame_images=frame_images
                ),
                parse=_parse_created_interaction,
                retry_policy=_GOOGLE_VIDEO_RETRY_POLICY,
            )
        else:
            job = _OPENROUTER_JOB
            job_id, created = await self.post_and_parse(
                VIDEO_CREATE_ENDPOINT,
                timeout=VIDEO_REQUEST_TIMEOUT_SECONDS,
                json=_video_payload(
                    self._model_id, prompt, options=options, frame_images=frame_images
                ),
                parse=_parse_created_video_response,
                retry_policy=NON_IDEMPOTENT_TASK_REQUEST_RETRY_POLICY,
            )
        if accepted is not None:
            try:
                await accepted(job_id, self._base_url)
            except Exception as error:
                raise VideoJobUnfinishedError(
                    job_id, "the accepted job could not be recorded"
                ) from error
        polling = asyncio.create_task(
            self._await_completion(
                job_id,
                created,
                job=job,
                ended_without_video=ended_without_video,
                poll_timeout=poll_timeout,
                poll_interval=VIDEO_POLL_INTERVAL_SECONDS
                if poll_interval is None
                else poll_interval,
            ),
            name="video-job-poll",
        )
        try:
            status_payload = await asyncio.shield(polling)
        except asyncio.CancelledError:
            if polling.done():
                if not polling.cancelled():
                    polling.exception()  # the caller's cancellation wins
            elif on_cancelled_job is not None:
                on_cancelled_job(
                    job_id,
                    asyncio.create_task(
                        self._cancel_and_follow(job_id, polling),
                        name="video-job-cancel",
                        eager_start=True,
                    )
                    if google and (cancel_at_provider is None or cancel_at_provider())
                    else polling,
                )
            else:
                polling.cancel()
            raise
        try:
            return await self._collect_video(job_id, status_payload)
        except VideoJobEndedError, ProviderContentRefusedError:
            if ended_without_video is not None:
                await ended_without_video()
            raise

    async def collect_existing(
        self,
        job_id: str,
        origin: str,
        *,
        on_usage: Callable[[Mapping[str, Any]], Awaitable[None]] | None = None,
    ) -> VideoGenerationResult | None:
        """Check one accepted job once, keeping credentials and the id on its original endpoint."""
        if origin != self._base_url:
            raise ConfigError("Video endpoint changed after submission")
        if not _usable_job_id(job_id):
            raise VideoJobUncollectableError(job_id, "invalid stored video job id")
        job = _GOOGLE_JOB if self._provider.adapter == "google" else _OPENROUTER_JOB
        status = await self._job_status(job_id, job)
        if on_usage is not None and (usage := self._video_usage(status)) is not None:
            await on_usage(usage)
        if failure := job.failure(status):
            raise VideoJobEndedError(str(failure), retryable=False)
        if status.get("status") not in job.done:
            return None
        try:
            return await self._collect_video(job_id, status)
        except VideoJobUnfinishedError as error:
            cause = error.__cause__
            if isinstance(cause, ProviderError) and cause.status_code in {404, 410}:
                raise VideoJobEndedError(
                    "The video is no longer available", retryable=False
                ) from cause
            raise

    async def _collect_video(
        self, job_id: str, status_payload: JsonObject
    ) -> VideoGenerationResult:
        if self._provider.adapter == "google":
            content, media_type, index = await _VIDEO_CONTENT_WORKERS.run(
                _google_video_content, job_id, status_payload
            )
            return VideoGenerationResult(
                data=content,
                media_type=media_type,
                model=self._model_id,
                job_id=job_id,
                usage=_interactions_usage(status_payload.get("usage")),
                raw=_without_video_data(status_payload),
                index=index,
            )
        safe_job_id = quote(job_id, safe="")
        try:
            content, media_type = await self.get_and_parse(
                f"/videos/{safe_job_id}/content?index=0",
                timeout=VIDEO_REQUEST_TIMEOUT_SECONDS,
                parse=_parse_video_content,
            )
            if not await _VIDEO_CONTENT_WORKERS.run(_has_video_frame, content, media_type):
                raise ProviderError("The downloaded video has no readable frame.", retryable=False)
        except VBotError as exc:
            raise VideoJobUnfinishedError(
                job_id, f"the finished video could not be downloaded: {exc}"
            ) from exc
        usage = status_payload.get("usage")
        return VideoGenerationResult(
            data=content,
            media_type=media_type,
            model=self._model_id,
            job_id=job_id,
            usage=dict(usage) if isinstance(usage, Mapping) else None,
            raw=dict(status_payload),
        )

    @override
    def _observe_json_response_usage(self, payload: Any) -> Mapping[str, Any] | None:
        return self._video_usage(payload) if isinstance(payload, Mapping) else None

    def _video_usage(self, body: Mapping[str, Any]) -> Mapping[str, Any] | None:
        raw_usage = body.get("usage")
        if self._provider.adapter == "google":
            return _interactions_usage(raw_usage)
        return raw_usage if isinstance(raw_usage, Mapping) else None

    async def _job_status(self, job_id: str, job: _JobWire) -> JsonObject:
        status = await self.get_and_parse(
            job.status_path.format(job_id=quote(job_id, safe="")),
            timeout=VIDEO_REQUEST_TIMEOUT_SECONDS,
            parse=job.parse,
        )
        if "id" in status and status["id"] != job_id:
            raise VideoJobUnfinishedError(job_id, "the status response named a different job")
        # Usage belongs to the accepted POST only after correlating this poll.
        if self._usage_observer is not None:
            await self._usage_observer.update_latest(self._video_usage(status))
        _check_status(status)
        return status

    async def _await_completion(
        self,
        job_id: str,
        status_payload: JsonObject,
        *,
        job: _JobWire,
        poll_timeout: float,
        poll_interval: float,
        ended_without_video: Callable[[], Awaitable[None]] | None = None,
    ) -> JsonObject:
        """Poll the job until it is done; a failed job raises its reason.

        Transient poll failures keep polling until the deadline; any other
        failure after submission leaves the job running at the provider.
        """

        delay = poll_interval
        last_problem = ""
        try:
            async with asyncio.timeout(poll_timeout):
                while status_payload.get("status") not in job.done:
                    failure = job.failure(status_payload)
                    if failure is not None:
                        if ended_without_video is not None:
                            await ended_without_video()
                        raise failure
                    await _sleep(delay)
                    delay = poll_interval
                    try:
                        # One wait policy for this accepted job, even when the
                        # outer task resolver is not managing request retries.
                        with caller_owns_retries():
                            status_payload = await self._job_status(job_id, job)
                        last_problem = ""
                    except VideoJobUnfinishedError:
                        raise
                    except VBotError as exc:
                        if not getattr(exc, "retryable", False):
                            raise VideoJobUnfinishedError(
                                job_id, f"checking its status failed: {exc}"
                            ) from exc
                        if isinstance(exc, ProviderError) and exc.retry_after is not None:
                            delay = max(delay, exc.retry_after)
                        last_problem = f" (the last status check failed: {exc})"
        except TimeoutError as exc:
            minutes = max(1, round(poll_timeout / 60))
            raise VideoJobUnfinishedError(
                job_id, f"it had not finished after {minutes} minutes{last_problem}"
            ) from exc
        return status_payload

    async def _cancel_and_follow(
        self, job_id: str, polling: asyncio.Task[JsonObject]
    ) -> JsonObject:
        """Cancel a Google interaction whose caller left, then follow it to its end."""

        try:
            # Take ownership before the handoff can shut down, but keep the
            # cancellation request off the original caller's return path.
            await asyncio.sleep(0)
            await self._request_cancel(job_id)
        except BaseException:
            await cancel_and_wait(polling)
            raise
        return await polling

    async def _request_cancel(self, job_id: str) -> None:
        """Ask Google to stop the interaction once; a failure leaves it running."""

        endpoint = f"{GOOGLE_INTERACTIONS_ENDPOINT}/{quote(job_id, safe='')}/cancel"
        try:
            async with self.http_client(VIDEO_REQUEST_TIMEOUT_SECONDS) as client:
                response = await client.post(endpoint, headers=await self._headers())
        except (httpx.HTTPError, VBotError) as exc:
            _LOGGER.debug(
                "Cancelling a video job failed (model=%s error=%s)",
                self._model_id,
                type(exc).__name__,
            )
            return
        if response.status_code >= 400:
            _LOGGER.debug(
                "Cancelling a video job failed (model=%s status=%s)",
                self._model_id,
                response.status_code,
            )


def _openrouter_job_failure(payload: Mapping[str, Any]) -> ProviderError | None:
    if payload.get("status") not in _TERMINAL_FAILURE_STATUSES:
        return None
    return _job_failure(payload)


def _job_failure(payload: Mapping[str, Any]) -> ProviderError:
    """Return the error a failed job reports: a refusal, or the provider's reason."""

    refusal = content_refusal_in(payload.get("error"))
    if refusal is not None:
        return refusal
    return ProviderError(
        f"OpenRouter video generation failed: {_video_error_message(payload)}",
        retryable=False,
    )


def _video_payload(
    model_id: str,
    prompt: str,
    *,
    options: JsonObject,
    frame_images: Sequence[tuple[str, ImageInput]],
) -> JsonObject:
    payload: JsonObject = {"model": model_id, "prompt": prompt}
    size = options.get("size")
    if not is_omittable_option(size):
        payload["size"] = size
    for name in ("resolution", "aspect_ratio", "generate_audio", "seed"):
        if "size" in payload and name in {"resolution", "aspect_ratio"}:
            continue
        value = options.get(name)
        if not is_omittable_option(value):
            payload[name] = value
    duration = _duration_seconds(options.get("duration"))
    if duration is not None:
        payload["duration"] = duration
    provider_options = options.get("provider_options")
    if isinstance(provider_options, dict) and provider_options:
        payload["provider"] = {"options": provider_options}
    if frame_images:
        payload["frame_images"] = [
            {
                "type": "image_url",
                "image_url": {
                    "url": (
                        f"data:{image.media_type};base64,"
                        f"{base64.b64encode(image.data).decode('ascii')}"
                    )
                },
                "frame_type": frame_type,
            }
            for frame_type, image in frame_images
        ]
    merge_extra_options(payload, options)
    return payload


def _duration_seconds(value: Any) -> int | None:
    if isinstance(value, str) and value.isdecimal():
        return int(value)
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _check_status(payload: Mapping[str, Any]) -> None:
    status = payload.get("status")
    if status is not None and not isinstance(status, str):
        raise ProviderError("Video generation failed: invalid job status.", retryable=False)


def _usable_job_id(value: object) -> TypeGuard[str]:
    # quote(..., safe="") leaves dot segments intact. HTTP clients normalize
    # those segments away, so they cannot identify a job at its original path.
    return (
        isinstance(value, str)
        and bool(value.strip())
        and value not in (".", "..")
        and replace_lone_surrogates(value) == value
    )


def _parse_created_video_response(response: httpx.Response) -> tuple[str, JsonObject]:
    payload = _parse_video_response(response)
    _check_status(payload)
    job_id = payload.get("id")
    if not _usable_job_id(job_id):
        raise ProviderError("OpenRouter did not return a video job id.", retryable=False)
    return job_id, payload


def _parse_video_response(response: httpx.Response) -> JsonObject:
    payload = decode_response_json(response, "OpenRouter video generation")
    if not isinstance(payload, Mapping):
        raise ProviderError("OpenRouter did not return a video job id.", retryable=False)
    return dict(payload)


def _parse_video_content(response: httpx.Response) -> tuple[bytes, str]:
    # A range was never requested. Even a recognizable prefix of a 206
    # response is not a complete download.
    if response.status_code != 200:
        raise ProviderError(
            f"OpenRouter did not return a complete video (HTTP {response.status_code}).",
            retryable=False,
        )
    media_type = sniff_media_type(response.content, "video")
    if not media_type.startswith("video/"):
        raise ProviderError("OpenRouter did not return recognizable video data.", retryable=False)
    return response.content, media_type


def _has_video_frame(data: bytes, media_type: str) -> bool:
    """A recognizable container prefix or embedded cover is not a finished clip."""
    import av
    from av.stream import Disposition

    demuxer = {
        "video/mp4": "mov",
        "video/quicktime": "mov",
        "video/webm": "matroska",
        "video/x-msvideo": "avi",
    }.get(media_type)
    if demuxer is None:
        return False
    # Keep the probe in memory and bound decoder work even for malformed metadata.
    options = {"protocol_whitelist": "pipe", "max_pixels": "33554432"}
    try:
        with av.open(io.BytesIO(data), mode="r", format=demuxer, options=options) as source:
            tracks = [
                track
                for track in source.streams.video
                if track.codec_context is not None
                and not track.disposition & Disposition.attached_pic
            ]
            if not tracks:
                return False
            for track in tracks:
                track.codec_context.thread_count = 1
                track.codec_context.options["max_pixels"] = options["max_pixels"]
            # Demux once, including delayed frames. A bad auxiliary stream
            # must not prevent a different decoder from producing a frame.
            failed: set[int] = set()
            for packet in source.demux(*tracks):
                if packet.stream_index in failed:
                    continue
                try:
                    if packet.decode():
                        return True
                except av.error.FFmpegError, ValueError, OverflowError:
                    failed.add(packet.stream_index)
                    if len(failed) == len(tracks):
                        break
            return False
    except av.error.FFmpegError, ValueError, OverflowError:
        return False


def _video_error_message(payload: Mapping[str, Any]) -> str:
    error = payload.get("error")
    if isinstance(error, str) and error:
        return error
    if isinstance(error, Mapping):
        message = error.get("message")
        if isinstance(message, str) and message:
            return message
    status = payload.get("status")
    return str(status) if status else "unknown failure"


def google_frame_problem(frames: Collection[str], duration: Any) -> str | None:
    """Return the local constraint that prevents this Gemini Omni frame combination."""
    if "last_frame" not in frames:
        return None
    if "first_frame" not in frames:
        return "A last_frame requires a first_frame with this video model."
    seconds = _duration_seconds(duration)
    if seconds is not None and seconds > GOOGLE_FRAME_PAIR_MAX_SECONDS:
        return (
            f"With both frames, use a duration of at most {GOOGLE_FRAME_PAIR_MAX_SECONDS} seconds."
        )
    return None


def _google_video_payload(
    model_id: str,
    prompt: str,
    *,
    options: JsonObject,
    frame_images: Sequence[tuple[str, ImageInput]],
) -> JsonObject:
    """Shape one background interaction for Gemini Omni.

    Frame images precede the prompt in first, last order under the
    ``image_to_video`` task, where the first image is the starting frame and
    an optional second one the ending frame; a last frame alone has no slot.
    """

    frames = dict(frame_images)
    if problem := google_frame_problem(frames, options.get("duration")):
        raise ProviderError(problem, retryable=False)
    response_format: JsonObject = {"type": "video"}
    for name in ("aspect_ratio", "resolution"):
        value = options.get(name)
        if not is_omittable_option(value):
            response_format[name] = value
    duration = _duration_seconds(options.get("duration"))
    if duration is not None:
        response_format["duration"] = f"{duration}s"
    ordered = sorted(frame_images, key=lambda frame: frame[0] != "first_frame")
    payload: JsonObject = {
        "model": model_id,
        "input": [
            *(
                {
                    "type": "image",
                    "data": base64.b64encode(image.data).decode("ascii"),
                    "mime_type": image.media_type,
                }
                for _, image in ordered
            ),
            {"type": "text", "text": prompt},
        ]
        if ordered
        else prompt,
        "response_format": response_format,
        # Background execution answers with the interaction id at once; it
        # needs a stored interaction, which the status polls read.
        "background": True,
        "store": True,
    }
    if ordered:
        payload["generation_config"] = {"video_config": {"task": "image_to_video"}}
    merge_extra_options(payload, options)
    return payload


def _parse_created_interaction(response: httpx.Response) -> tuple[str, JsonObject]:
    payload = _parse_interaction(response)
    _check_status(payload)
    job_id = payload.get("id")
    if not _usable_job_id(job_id):
        raise ProviderError("Google did not return a video interaction id.", retryable=False)
    return job_id, payload


def _parse_interaction(response: httpx.Response) -> JsonObject:
    payload = decode_response_json(response, "Google video generation")
    if not isinstance(payload, Mapping):
        raise ProviderError(
            "Google answered the video request with a non-object body.", retryable=False
        )
    result = dict(payload)
    errors = payload.get("errors")
    status = payload.get("status")
    if isinstance(status, str) and (status in _GOOGLE_FAILURE_STATUSES or status == "incomplete"):
        key = response.request.headers.get("x-goog-api-key")

        def clean(value: Any) -> str:
            if not isinstance(value, str):
                return ""
            if key:
                value = value.replace(key, "[REDACTED]")
            return " ".join(replace_lone_surrogates(value).split())

        if isinstance(errors, list):
            result["errors"] = [
                {"code": clean(item.get("code")), "message": clean(item.get("message"))}
                for item in errors
                if isinstance(item, Mapping)
            ]
        if status == "incomplete" and isinstance(steps := result.get("steps"), list):
            for step in steps:
                if not isinstance(step, dict) or step.get("type") != "model_output":
                    continue
                if isinstance(content := step.get("content"), list):
                    for item in content:
                        if isinstance(item, dict) and item.get("type") == "text":
                            item["text"] = clean(item.get("text"))
    return result


def _google_job_failure(payload: Mapping[str, Any]) -> ProviderError | None:
    status = payload.get("status")
    if not isinstance(status, str) or status not in _GOOGLE_FAILURE_STATUSES:
        return None
    return _google_failure(status, payload.get("errors"))


def _google_failure(status: str, errors: Any) -> ProviderError:
    """Classify all terminal diagnostics before bounding the displayed reasons."""
    refusals: set[str] = set()
    limits: set[str] = set()
    coded: set[str] = set()
    others: set[str] = set()
    for item in errors if isinstance(errors, list) else ():
        code = item["code"].rsplit("/", 1)[-1].strip()
        message = item["message"]
        if content_refusal_in({"code": code.lower(), "message": message}) is not None:
            refusals.add(message or code)
            continue
        reason = f"{code}: {message}" if code and message else code or message
        if code.upper() == "RESOURCE_EXHAUSTED":
            limits.add(reason)
        elif code and code.upper() not in {"UNKNOWN", "INTERNAL"}:
            coded.add(reason)
        elif reason:
            others.add(reason)

    # A refusal forbids automatic fallback even alongside a quota error.
    # Give short, actionable reasons room before any verbose generic message.
    reasons = list(
        dict.fromkeys(
            reason
            for group in (refusals, limits, coded, others)
            for reason in sorted(group, key=lambda text: (len(text), text))
        )
    )
    if len(reasons) > 1 and (reasons[0] in others or reasons[1] not in others):
        # The foreground Tool shows 200 characters including the prefix.
        # Reserve room for the second cause, without cutting an explicit
        # diagnosis to make room for a generic message.
        pair_budget = 144
        first_limit = pair_budget - min(len(reasons[1]), pair_budget // 2)
        if len(reasons[0]) > first_limit:
            reasons[0] = reasons[0][: first_limit - 3].rstrip() + "..."
    detail = " | ".join(reasons) or "no reason given"
    if len(detail) > _MAX_REASON_CHARS:
        detail = detail[: _MAX_REASON_CHARS - 3].rstrip() + "..."
    if refusals:
        return ProviderContentRefusedError(detail)
    if limits:
        return ProviderUsageLimitError(f"Google video generation ran out of quota ({detail})")
    return ProviderError(f"Google video generation {status} ({detail})", retryable=False)


def _google_video_content(job_id: str, payload: Mapping[str, Any]) -> tuple[bytes, str, int]:
    """Return the first readable inline video and its zero-based position.

    Text alone implies refusal only on completion, not on early termination.
    A video vBot cannot decode or collect inline still has a job id at Google.
    """

    videos: list[Mapping[str, Any]] = []
    texts: list[str] = []
    steps = payload.get("steps")
    for step in steps if isinstance(steps, list) else ():
        if not isinstance(step, Mapping) or step.get("type") != "model_output":
            continue
        content = step.get("content")
        for item in content if isinstance(content, list) else ():
            if not isinstance(item, Mapping):
                continue
            if item.get("type") == "video":
                videos.append(item)
            elif (
                item.get("type") == "text"
                and isinstance(item.get("text"), str)
                and (text := item["text"].strip())
            ):
                texts.append(text)
    if not videos:
        if payload.get("status") == "incomplete":
            detail = "Google ended the video job (incomplete) without a video."
            if errors := payload.get("errors"):
                failure = _google_failure("incomplete", errors)
                if isinstance(failure, ProviderContentRefusedError):
                    raise failure
                detail = f"{detail} {failure}"
            if texts:
                message = " ".join(texts)
                if content_refusal_in(message):
                    raise ProviderContentRefusedError(message[:_MAX_REASON_CHARS])
                detail += f" Provider note: {message[:_MAX_REASON_CHARS]}"
            raise VideoJobEndedError(detail, retryable=False)
        if texts:
            raise ProviderContentRefusedError("\n".join(texts)[:_MAX_REASON_CHARS])
        raise VideoJobEndedError(
            f"Google ended the video job ({payload.get('status')}) without a video.",
            retryable=False,
        )
    for index, video in enumerate(videos):
        data = video.get("data")
        if not isinstance(data, str) or not data:
            continue
        try:
            content_bytes = base64.b64decode(data, validate=True)
        except binascii.Error, ValueError:
            continue
        media_type = sniff_media_type(content_bytes, "video")
        if _has_video_frame(content_bytes, media_type):
            return content_bytes, media_type, index
    raise VideoJobUncollectableError(job_id, "Google returned no readable inline video")


def _without_video_data(payload: Mapping[str, Any]) -> JsonObject:
    """Return the interaction without inline media, which the result carries as bytes."""

    raw = dict(payload)
    steps = raw.get("steps")
    if isinstance(steps, list):
        raw["steps"] = [
            {
                **step,
                "content": [
                    {key: value for key, value in item.items() if key != "data"}
                    if isinstance(item, Mapping)
                    else item
                    for item in step["content"]
                ],
            }
            if isinstance(step, Mapping) and isinstance(step.get("content"), list)
            else step
            for step in steps
        ]
    return raw


def _interactions_usage(raw: Any) -> JsonObject | None:
    """Project Interactions API Usage onto the canonical counters.

    ``total_output_tokens`` excludes ``total_thought_tokens`` (the reference's
    example totals add both), so together they make the output, as Gemini's
    candidates and thoughts do on ``generateContent``.
    """

    if not isinstance(raw, Mapping):
        return None

    fields = {
        "total_input_tokens": "promptTokenCount",
        "total_cached_tokens": "cachedContentTokenCount",
        "total_output_tokens": "candidatesTokenCount",
        "total_thought_tokens": "thoughtsTokenCount",
    }
    return _normalize_gemini_usage(
        {canonical: raw[key] for key, canonical in fields.items() if key in raw}
    )


_OPENROUTER_JOB = _JobWire(
    status_path=VIDEO_CREATE_ENDPOINT + "/{job_id}",
    parse=_parse_video_response,
    done=frozenset({"completed"}),
    failure=_openrouter_job_failure,
)
_GOOGLE_JOB = _JobWire(
    status_path=GOOGLE_INTERACTIONS_ENDPOINT + "/{job_id}",
    parse=_parse_interaction,
    done=_GOOGLE_DONE_STATUSES,
    failure=_google_job_failure,
)

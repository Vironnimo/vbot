"""Wire facts learned from live Provider traffic (wire profile layer 8).

Codecs report what a Provider actually did for one (Provider, Connection,
Model): which readable field carried reasoning, whether reasoning came back at
all, which optional parameter the wire rejected, which parameters it accepts
only one of at a time, which effort value it refused (``none`` also for a
refused explicit off), whether the Model reasons although the request
turned reasoning off, and the output maximum, Context window and image count a rejection
stated. The resolver turns these facts
into profile values below every explicit Model entry, so a configured or
verified profile always wins and an unconfigured Model improves after its first
responses instead of failing the same way on every request. A stated output
maximum or image count is the exception: it bounds every layer (``wire_profiles``), because no
entry can make the wire accept more than the Provider says it does.

A rejection is not forever: each rejected parameter, parameter group or effort,
an ignored off and a stated limit expire ``REJECTION_TTL`` after they were
learned, so a one-off or misattributed rejection heals by itself (the learner
retries a rejected request at once, so re-learning a rejection that still holds
costs one extra request). ``forget`` drops facts on request
(``model.forget_wire_facts``).

The store is a disposable cache, not a durable document: it lives at
``<data-dir>/artifacts/wire-observations.json``, an unreadable or foreign file
starts empty, and writes are debounced atomic replaces off the caller's thread.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from core.utils.atomic import atomic_write_text
from core.utils.logging import get_logger

_LOGGER = get_logger("providers.wire_observations")

OBSERVATIONS_FORMAT_VERSION = 2
OBSERVATIONS_FILE_NAME = "wire-observations.json"
REJECTION_TTL = timedelta(days=30)
# Route-specific rejection evidence. Temporary service policies and gateway size
# limits get a fresh probe soon. Model-load pressure stays in this process.
ROUTE_FACT_TTL = {
    "output_field": timedelta(days=30),
    "stream_options": timedelta(days=30),
    "think": timedelta(days=30),
    "image/webp": timedelta(days=7),
    "image/gif": timedelta(days=7),
    "service_tier": timedelta(minutes=15),
    "stream": timedelta(minutes=15),
    "body_bytes": timedelta(minutes=15),
    "load_window": timedelta(minutes=15),
}
type RouteFactKey = tuple[str, str, str, str, str, str]
EXCLUSIVE_GROUP_SEPARATOR = "+"
_DEFAULT_SAVE_DELAY_SECONDS = 2.0
_MAX_LIST_ENTRIES = 16

Clock = Callable[[], datetime]
# A rejection's identity within one target: ("parameter" | "exclusive" | "effort", name),
# _OFF_IGNORED, _EFFORT_UPDATES_REJECTED or a stated limit; an exclusive group's
# name joins its parameters with ``+`` in the order kept first.
_Rejection = tuple[str, str]
_RejectionTimes = dict[str, dict[_Rejection, datetime]]
_OFF_IGNORED: _Rejection = ("off", "ignored")
_EFFORT_UPDATES_REJECTED: _Rejection = ("effort_updates", "rejected")
_MAX_OUTPUT_STATED: _Rejection = ("limit", "max_output_tokens")
_CONTEXT_WINDOW_STATED: _Rejection = ("limit", "context_window")
_IMAGE_COUNT_STATED: _Rejection = ("limit", "request_max_images")


@dataclass(frozen=True)
class ObservedFacts:
    """What live traffic showed for one (Provider, Connection, Model)."""

    reasoning_field: str | None = None
    rejected_parameters: tuple[str, ...] = ()
    exclusive_parameters: tuple[str, ...] = ()
    """Groups the wire accepts only one parameter of, each ``+``-joined, the kept one first."""
    rejected_efforts: tuple[str, ...] = ()
    reasoning_returned: bool = False
    off_ignored: bool = False
    """The Model reasoned although the request turned reasoning off."""
    effort_updates_rejected: bool = False
    """The wire rejected a mid-conversation effort update for this Model."""
    max_output_tokens: int | None = None
    """The output maximum a rejection stated for this Model on this Connection."""
    context_window: int | None = None
    """The Context window a rejection stated for this Model on this Connection."""
    request_max_images: int | None = None
    """The image count a rejection stated for this Model on this Connection."""

    def is_empty(self) -> bool:
        return self == _NO_FACTS

    def without(self, rejection: _Rejection) -> ObservedFacts:
        kind, name = rejection
        if kind == "parameter":
            return replace(
                self,
                rejected_parameters=tuple(
                    item for item in self.rejected_parameters if item != name
                ),
            )
        if kind == "exclusive":
            return replace(
                self,
                exclusive_parameters=tuple(
                    item for item in self.exclusive_parameters if item != name
                ),
            )
        if rejection == _OFF_IGNORED:
            return replace(self, off_ignored=False)
        if rejection == _EFFORT_UPDATES_REJECTED:
            return replace(self, effort_updates_rejected=False)
        if rejection == _MAX_OUTPUT_STATED:
            return replace(self, max_output_tokens=None)
        if rejection == _CONTEXT_WINDOW_STATED:
            return replace(self, context_window=None)
        if rejection == _IMAGE_COUNT_STATED:
            return replace(self, request_max_images=None)
        return replace(
            self, rejected_efforts=tuple(item for item in self.rejected_efforts if item != name)
        )


_NO_FACTS = ObservedFacts()


def _key(provider_id: str, connection_id: str, model_id: str) -> str:
    return f"{provider_id}|{connection_id}|{model_id.split('::', 1)[0]}"


class WireObservations:
    """In-memory observation store with a debounced on-disk cache."""

    def __init__(
        self,
        path: Path | None,
        *,
        save_delay: float | None = _DEFAULT_SAVE_DELAY_SECONDS,
        logger: Any | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._path = path
        self._save_delay = save_delay
        self._logger = logger if logger is not None else _LOGGER
        self._clock: Clock = clock if clock is not None else _utc_now
        self._route_facts: dict[RouteFactKey, tuple[int, datetime]] = {}
        self._facts: dict[str, ObservedFacts] = {}
        self._learned_at: _RejectionTimes = {}
        self._next_expiry: datetime | None = None
        self._generation = 0
        self._lock = threading.Lock()
        self._timer: threading.Timer | None = None
        self._dirty = False

    @classmethod
    def load(
        cls,
        path: Path | None,
        *,
        save_delay: float | None = _DEFAULT_SAVE_DELAY_SECONDS,
        logger: Any | None = None,
        clock: Clock | None = None,
    ) -> WireObservations:
        store = cls(path, save_delay=save_delay, logger=logger, clock=clock)
        if path is not None:
            store._facts, store._learned_at = _read(
                path, store._logger, store._clock(), store._route_facts
            )
            store._next_expiry = _next_expiry(store._learned_at)
            store._expire()
        return store

    @property
    def generation(self) -> int:
        """Changes whenever a fact changes or expires (resolved profiles key on it)."""

        self._expire()
        return self._generation

    def facts_for(self, provider_id: str, connection_id: str, model_id: str) -> ObservedFacts:
        self._expire()
        return self._facts.get(_key(provider_id, connection_id, model_id), _NO_FACTS)

    def snapshot(self) -> Mapping[str, ObservedFacts]:
        self._expire()
        with self._lock:
            return dict(self._facts)

    # -- recording -------------------------------------------------------------

    def route_fact(self, key: RouteFactKey) -> int | None:
        with self._lock:
            stored = self._route_facts.get(key)
            if stored is None:
                return None
            if self._clock() >= stored[1]:
                self._route_facts.pop(key)
                return None
            return stored[0]

    def remember_route(self, key: RouteFactKey, value: int) -> None:
        with self._lock:
            self._route_facts[key] = (value, self._clock() + ROUTE_FACT_TTL[key[-1]])
            if len(self._route_facts) > 512:
                del self._route_facts[next(iter(self._route_facts))]
            self._dirty = True
        self._schedule_save()

    def record_reasoning_field(
        self, provider_id: str, connection_id: str, model_id: str, field: str
    ) -> None:
        """The readable reasoning of a response arrived in ``field``."""

        if not field:
            return
        self._update(
            provider_id,
            connection_id,
            model_id,
            lambda facts: replace(facts, reasoning_field=field, reasoning_returned=True),
            f"reasoning arrives in {field!r}",
        )

    def record_reasoning_returned(
        self, provider_id: str, connection_id: str, model_id: str
    ) -> None:
        """A reasoning request returned reasoning (text, opaque state or tokens)."""

        self._update(
            provider_id,
            connection_id,
            model_id,
            lambda facts: replace(facts, reasoning_returned=True),
            None,
        )

    def record_rejected_parameter(
        self, provider_id: str, connection_id: str, model_id: str, parameter: str
    ) -> None:
        """The wire rejected the optional request parameter ``parameter``."""

        self._update(
            provider_id,
            connection_id,
            model_id,
            lambda facts: replace(
                facts, rejected_parameters=_with(facts.rejected_parameters, parameter)
            ),
            f"the wire rejects parameter {parameter!r}",
            rejection=("parameter", parameter),
        )

    def record_exclusive_parameters(
        self, provider_id: str, connection_id: str, model_id: str, group: Sequence[str]
    ) -> None:
        """The wire accepts only one of ``group`` per request; the first is the one kept."""

        name = EXCLUSIVE_GROUP_SEPARATOR.join(group)
        self._update(
            provider_id,
            connection_id,
            model_id,
            lambda facts: replace(
                facts, exclusive_parameters=_with(facts.exclusive_parameters, name)
            ),
            f"the wire accepts only one of {', '.join(repr(item) for item in group)}",
            rejection=("exclusive", name),
        )

    def record_rejected_effort(
        self, provider_id: str, connection_id: str, model_id: str, effort: str
    ) -> None:
        """The wire rejected the reasoning effort value ``effort``.

        ``none`` also records a rejected explicit off (``thinking: {type:
        disabled}``), which the resolver turns into an omitted off render.
        """

        self._update(
            provider_id,
            connection_id,
            model_id,
            lambda facts: replace(facts, rejected_efforts=_with(facts.rejected_efforts, effort)),
            f"the wire rejects reasoning effort {effort!r}",
            rejection=("effort", effort),
        )

    def record_off_ignored(self, provider_id: str, connection_id: str, model_id: str) -> None:
        """The Model returned reasoning although the request turned reasoning off."""

        self._update(
            provider_id,
            connection_id,
            model_id,
            lambda facts: replace(facts, off_ignored=True, reasoning_returned=True),
            "the Model ignores reasoning off; effort none sends the lowest level",
            rejection=_OFF_IGNORED,
        )

    def record_effort_updates_rejected(
        self, provider_id: str, connection_id: str, model_id: str
    ) -> None:
        """The wire rejected a mid-conversation effort update for the Model."""

        self._update(
            provider_id,
            connection_id,
            model_id,
            lambda facts: replace(facts, effort_updates_rejected=True),
            "the wire rejects effort updates; an effort change sets the request effort",
            rejection=_EFFORT_UPDATES_REJECTED,
        )

    def record_max_output_tokens(
        self, provider_id: str, connection_id: str, model_id: str, limit: int
    ) -> None:
        """A rejection stated ``limit`` as the Model's output maximum on the wire."""

        self._update(
            provider_id,
            connection_id,
            model_id,
            lambda facts: replace(facts, max_output_tokens=limit),
            f"the wire allows at most {limit} output tokens",
            rejection=_MAX_OUTPUT_STATED,
        )

    def record_context_window(
        self, provider_id: str, connection_id: str, model_id: str, window: int
    ) -> None:
        """A rejection stated ``window`` as the Model's Context window on the wire."""

        self._update(
            provider_id,
            connection_id,
            model_id,
            lambda facts: replace(facts, context_window=window),
            f"the wire serves a Context window of {window} tokens",
            rejection=_CONTEXT_WINDOW_STATED,
        )

    def record_request_max_images(
        self, provider_id: str, connection_id: str, model_id: str, limit: int
    ) -> None:
        """A rejection stated the maximum image count for one request."""

        self._update(
            provider_id,
            connection_id,
            model_id,
            lambda facts: replace(facts, request_max_images=limit),
            f"the wire allows at most {limit} images per request",
            rejection=_IMAGE_COUNT_STATED,
        )

    def forget(
        self,
        provider_id: str,
        connection_id: str | None = None,
        model_id: str | None = None,
    ) -> int:
        """Drop the facts of a Provider, optionally narrowed to one Connection and Model.

        Returns how many (Connection, Model) targets lost their facts.
        """

        bare_model = model_id.split("::", 1)[0] if model_id is not None else None

        def selected(key: str) -> bool:
            provider, connection, model = key.split("|", 2)
            return (
                provider == provider_id
                and (connection_id is None or connection == connection_id)
                and (bare_model is None or model == bare_model)
            )

        with self._lock:
            removed = [key for key in self._facts if selected(key)]
            route_targets = set()
            for target in tuple(self._route_facts):
                if (
                    target[0] == provider_id
                    and connection_id in (None, target[1])
                    and bare_model in (None, target[4])
                ):
                    del self._route_facts[target]
                    route_targets.add(_key(target[0], target[1], target[4]))
            if not removed and not route_targets:
                return 0
            for key in removed:
                del self._facts[key]
                self._learned_at.pop(key, None)
            self._next_expiry = _next_expiry(self._learned_at)
            self._generation += 1
            self._dirty = True
        self._logger.info(
            "Forgot learned wire facts (provider=%s connection=%s model=%s targets=%s)",
            provider_id,
            connection_id or "*",
            bare_model or "*",
            len(set(removed) | route_targets),
        )
        self._schedule_save()
        return len(set(removed) | route_targets)

    def _expire(self) -> None:
        """Drop every rejection learned ``REJECTION_TTL`` or longer ago."""

        next_expiry = self._next_expiry
        if next_expiry is None:
            return
        now = self._clock()
        if now < next_expiry:
            return
        cutoff = now - REJECTION_TTL
        with self._lock:
            expired = [
                (key, rejection)
                for key, rejections in self._learned_at.items()
                for rejection, learned_at in rejections.items()
                if learned_at <= cutoff
            ]
            for key, rejection in expired:
                rejections = self._learned_at[key]
                del rejections[rejection]
                if not rejections:
                    del self._learned_at[key]
                facts = self._facts.get(key, _NO_FACTS).without(rejection)
                if facts.is_empty():
                    self._facts.pop(key, None)
                else:
                    self._facts[key] = facts
            self._next_expiry = _next_expiry(self._learned_at)
            if not expired:
                return
            self._generation += 1
            self._dirty = True
        self._logger.info(
            "Expired %s learned wire rejection(s) after %s days",
            len(expired),
            REJECTION_TTL.days,
        )
        self._schedule_save()

    def _update(
        self,
        provider_id: str,
        connection_id: str,
        model_id: str,
        change: Callable[[ObservedFacts], ObservedFacts],
        description: str | None,
        *,
        rejection: _Rejection | None = None,
    ) -> None:
        key = _key(provider_id, connection_id, model_id)
        with self._lock:
            current = self._facts.get(key, _NO_FACTS)
            updated = change(current)
            if updated == current:
                return
            self._facts[key] = updated
            if rejection is not None:
                times = self._learned_at.setdefault(key, {})
                times[rejection] = self._clock()
                # ``_with`` keeps the newest entries only; forget the evicted ones' times.
                kept = (
                    {("parameter", name) for name in updated.rejected_parameters}
                    | {("exclusive", name) for name in updated.exclusive_parameters}
                    | {("effort", name) for name in updated.rejected_efforts}
                    | ({_OFF_IGNORED} if updated.off_ignored else set())
                    | ({_EFFORT_UPDATES_REJECTED} if updated.effort_updates_rejected else set())
                    | ({_MAX_OUTPUT_STATED} if updated.max_output_tokens is not None else set())
                    | ({_CONTEXT_WINDOW_STATED} if updated.context_window is not None else set())
                    | ({_IMAGE_COUNT_STATED} if updated.request_max_images is not None else set())
                )
                for evicted in [item for item in times if item not in kept]:
                    del times[evicted]
                self._next_expiry = _next_expiry(self._learned_at)
            self._generation += 1
            self._dirty = True
        if description is not None:
            self._logger.info(
                "Learned wire fact for %s:%s model %s: %s",
                provider_id,
                connection_id,
                model_id.split("::", 1)[0],
                description,
            )
        self._schedule_save()

    # -- persistence -------------------------------------------------------------

    def _schedule_save(self) -> None:
        if self._path is None or self._save_delay is None:
            return
        with self._lock:
            if self._timer is not None:
                return
            timer = threading.Timer(self._save_delay, self.flush)
            timer.daemon = True
            self._timer = timer
        try:
            timer.start()
        except RuntimeError as error:
            with self._lock:
                if self._timer is timer:
                    self._timer = None
            self._logger.warning("Could not schedule saving wire observations: %s", error)

    def flush(self) -> None:
        """Write pending changes now (best effort; a failure is logged)."""

        with self._lock:
            self._timer = None
            if not self._dirty or self._path is None:
                return
            document = _document(self._facts, self._learned_at)
            routes = [
                [*key, value, expiry.isoformat()]
                for key, (value, expiry) in self._route_facts.items()
                if key[-1] != "load_window" and expiry > self._clock()
            ]
            if routes:
                document["routes"] = routes
            self._dirty = False
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(self._path, json.dumps(document, indent=1, sort_keys=True))
        except OSError as exc:
            self._logger.warning("Could not save wire observations to %s: %s", self._path, exc)

    def close(self) -> None:
        with self._lock:
            timer = self._timer
            self._timer = None
        if timer is not None:
            timer.cancel()
        self.flush()


def _with(values: tuple[str, ...], value: str) -> tuple[str, ...]:
    if not value or value in values:
        return values
    return (*values, value)[-_MAX_LIST_ENTRIES:]


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _next_expiry(learned_at: _RejectionTimes) -> datetime | None:
    times = [at for rejections in learned_at.values() for at in rejections.values()]
    return min(times) + REJECTION_TTL if times else None


def _document(facts: Mapping[str, ObservedFacts], learned_at: _RejectionTimes) -> dict[str, Any]:
    targets: dict[str, Any] = {}
    for key, item in sorted(facts.items()):
        times = learned_at.get(key, {})
        entry: dict[str, Any] = {}
        if item.reasoning_field:
            entry["reasoning_field"] = item.reasoning_field
        if item.rejected_parameters:
            entry["rejected_parameters"] = {
                name: _stamp(times.get(("parameter", name))) for name in item.rejected_parameters
            }
        if item.exclusive_parameters:
            entry["exclusive_parameters"] = {
                name: _stamp(times.get(("exclusive", name))) for name in item.exclusive_parameters
            }
        if item.rejected_efforts:
            entry["rejected_efforts"] = {
                name: _stamp(times.get(("effort", name))) for name in item.rejected_efforts
            }
        if item.reasoning_returned:
            entry["reasoning_returned"] = True
        if item.off_ignored:
            entry["off_ignored"] = _stamp(times.get(_OFF_IGNORED))
        if item.effort_updates_rejected:
            entry["effort_updates_rejected"] = _stamp(times.get(_EFFORT_UPDATES_REJECTED))
        if item.max_output_tokens is not None:
            entry["max_output_tokens"] = {
                "value": item.max_output_tokens,
                "learned_at": _stamp(times.get(_MAX_OUTPUT_STATED)),
            }
        if item.context_window is not None:
            entry["context_window"] = {
                "value": item.context_window,
                "learned_at": _stamp(times.get(_CONTEXT_WINDOW_STATED)),
            }
        if item.request_max_images is not None:
            entry["request_max_images"] = {
                "value": item.request_max_images,
                "learned_at": _stamp(times.get(_IMAGE_COUNT_STATED)),
            }
        if entry:
            targets[key] = entry
    return {"format_version": OBSERVATIONS_FORMAT_VERSION, "targets": targets}


def _stamp(value: datetime | None) -> str:
    return (value if value is not None else _utc_now()).isoformat()


def _read(
    path: Path, logger: Any, now: datetime, route_facts: dict[RouteFactKey, tuple[int, datetime]]
) -> tuple[dict[str, ObservedFacts], _RejectionTimes]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, {}
    except (OSError, RecursionError, ValueError) as exc:
        logger.warning("Ignoring unreadable wire observations %s: %s", path, exc)
        return {}, {}
    if not isinstance(raw, Mapping) or raw.get("format_version") != OBSERVATIONS_FORMAT_VERSION:
        logger.warning("Ignoring wire observations %s with an unknown format", path)
        return {}, {}
    routes = raw.get("routes")
    if isinstance(routes, list):
        for item in routes[-512:]:
            if not isinstance(item, list) or len(item) != 8:
                continue
            provider, connection, endpoint, account, model, name, value, stamp = item
            if (
                not all(isinstance(part, str) for part in item[:6])
                or name not in ROUTE_FACT_TTL
                or name == "load_window"
                or type(value) is not int
                or value < 1
                or not isinstance(stamp, str)
            ):
                continue
            try:
                expiry = datetime.fromisoformat(stamp)
            except ValueError:
                continue
            if expiry.tzinfo is not None and now < expiry <= now + ROUTE_FACT_TTL[name]:
                route_facts[(provider, connection, endpoint, account, model, name)] = (
                    value,
                    expiry,
                )
    targets = raw.get("targets")
    if not isinstance(targets, Mapping):
        return {}, {}
    facts: dict[str, ObservedFacts] = {}
    learned_at: _RejectionTimes = {}
    for key, entry in targets.items():
        if not isinstance(key, str) or key.count("|") != 2 or not isinstance(entry, Mapping):
            continue
        field = entry.get("reasoning_field")
        parameters = _rejections(entry.get("rejected_parameters"), now)
        groups = {
            name: at
            for name, at in _rejections(entry.get("exclusive_parameters"), now).items()
            if len(name.split(EXCLUSIVE_GROUP_SEPARATOR)) >= 2
        }
        efforts = _rejections(entry.get("rejected_efforts"), now)
        off_ignored = _flag(entry.get("off_ignored"), now)
        effort_updates_rejected = _flag(entry.get("effort_updates_rejected"), now)
        max_output = _limit(entry.get("max_output_tokens"), now)
        context_window = _limit(entry.get("context_window"), now)
        image_count = _limit(entry.get("request_max_images"), now)
        times: dict[_Rejection, datetime] = {
            ("parameter", name): at for name, at in parameters.items()
        }
        times.update({("exclusive", name): at for name, at in groups.items()})
        times.update({("effort", name): at for name, at in efforts.items()})
        if off_ignored is not None:
            times[_OFF_IGNORED] = off_ignored
        if effort_updates_rejected is not None:
            times[_EFFORT_UPDATES_REJECTED] = effort_updates_rejected
        if max_output is not None:
            times[_MAX_OUTPUT_STATED] = max_output[1]
        if context_window is not None:
            times[_CONTEXT_WINDOW_STATED] = context_window[1]
        if image_count is not None:
            times[_IMAGE_COUNT_STATED] = image_count[1]
        if times:
            learned_at[key] = times
        facts[key] = ObservedFacts(
            reasoning_field=field if isinstance(field, str) and field else None,
            rejected_parameters=tuple(parameters),
            exclusive_parameters=tuple(groups),
            rejected_efforts=tuple(efforts),
            reasoning_returned=entry.get("reasoning_returned") is True,
            off_ignored=off_ignored is not None,
            effort_updates_rejected=effort_updates_rejected is not None,
            max_output_tokens=max_output[0] if max_output is not None else None,
            context_window=context_window[0] if context_window is not None else None,
            request_max_images=image_count[0] if image_count is not None else None,
        )
    return facts, learned_at


def _limit(value: Any, now: datetime) -> tuple[int, datetime] | None:
    """Read a stated limit ``{value, learned_at}``; ``None`` when absent or unreadable."""

    if not isinstance(value, Mapping):
        return None
    limit = value.get("value")
    if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
        return None
    learned_at = _flag(value.get("learned_at"), now)
    return limit, learned_at if learned_at is not None else now


def _flag(stamp: Any, now: datetime) -> datetime | None:
    """Read a learned flag's time; ``None`` when the flag is unset or expired."""

    if stamp in (None, False):
        return None
    return _rejections({"flag": stamp}, now).get("flag")


def _rejections(value: Any, now: datetime) -> dict[str, datetime]:
    """Read ``{name: learned_at}``; a missing or unreadable time counts as learned now."""

    if not isinstance(value, Mapping):
        return {}
    rejections: dict[str, datetime] = {}
    for name, stamp in list(value.items())[:_MAX_LIST_ENTRIES]:
        if not isinstance(name, str) or not name:
            continue
        learned_at = now
        if isinstance(stamp, str):
            try:
                parsed = datetime.fromisoformat(stamp)
            except ValueError:
                parsed = None
            if parsed is not None and parsed.tzinfo is not None and parsed <= now:
                learned_at = parsed
        rejections[name] = learned_at
    return rejections

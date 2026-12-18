"""Run-local request image admission and prompt-epoch retirement."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from enum import StrEnum

from core.attachments.images import (
    OriginalImageData,
    PixelExactImageData,
    ReadImageData,
    image_payload_digest,
)
from core.chat._quick_chat import QuickChatNote
from core.chat.messages import ChatMessage, JsonObject
from core.providers.adapter import TOOL_RESULT_CONTENT_BLOCKS_FIELD
from core.providers.errors import ProviderImageLimitError
from core.tools.on_demand import CALL_TOOL_NAME
from core.utils.ids import is_safe_id

# Compaction starts a new epoch without it.
PINNED_IMAGE_RETIREMENT_SLOT = "pinned_image_retirement"
# Delivery evidence survives Compaction, which resets retirement but retains images.
PINNED_IMAGE_DELIVERY_SLOT = "pinned_image_delivery"
_SEEN_NOTE = "This image was shown to you earlier and is now omitted."
_READ_AGAIN = " Use read on the path below to view it again."
_OMITTED_NOTE = "This image was omitted to fit the request."
_READ_SEPARATELY = " Use read on the path below to view it separately."
_TOO_LARGE_NOTE = (
    "[This image did not fit alongside the conversation. Use a smaller copy or a crop if needed.]"
)


# (role, message identity, block index): where an image sits in every request.
_ImageAddress = tuple[str, str, int]
# The address plus a payload digest: which exact pixels a response acknowledged.
_ImageKey = tuple[str, str, int, str]
# None holds the normal Session view. A temporary route may encode different bytes.
_Deliveries = dict[str | None, set[_ImageKey]]


class _Omission(StrEnum):
    """Fields of the retirement pin. Only the original payloads were delivered."""

    DELIVERED = "payloads"
    DEFERRED = "deferred"
    TOO_LARGE = "too_large"

    def note(self, can_read_file: bool) -> str:
        if self is _Omission.DELIVERED:
            return f"[{_SEEN_NOTE}{_READ_AGAIN if can_read_file else ''}]"
        if self is _Omission.TOO_LARGE:
            return _TOO_LARGE_NOTE
        return f"[{_OMITTED_NOTE}{_READ_SEPARATELY if can_read_file else ''}]"


class _Repeat(dict[str, object]):
    """A wire text block. Recheck its source when projecting a changed live view."""

    original: JsonObject

    def __init__(
        self,
        block: JsonObject,
        source: _ImageKey,
        source_data: str,
        source_id: str | None,
        screenshot_id: str | None,
    ):
        note = (
            f'[Same pixels as screenshot_id="{source_id}".]'
            if source_id
            else "[Same image as the last visible read of this file.]"
        )
        super().__init__(type="text", text=note)
        # A long sequence of unchanged screenshots must retain just one payload.
        original = block.original if isinstance(block, _Repeat) else block
        self.original = {**original, "base64": source_data}
        self.screenshot_id = screenshot_id
        self.source = source


def original_image_block(block: JsonObject) -> JsonObject:
    """Reapply route capabilities to a live-only image before matching it again."""
    if not isinstance(block, _Repeat):
        return block
    data = block.original["base64"]
    if not isinstance(data, PixelExactImageData):
        return block.original
    tagged = PixelExactImageData(
        data,
        data.max_output_bytes,
        data.original_digest,
        data.screenshot_target,
        block.screenshot_id,
    )
    return {**block.original, "base64": tagged}


def expand_repeated_images(messages: list[JsonObject]) -> list[JsonObject]:
    """Expose every active image to context hooks, including copies they can redact."""
    result = list(messages)
    for index, message in enumerate(messages):
        field = "content" if message.get("role") == "user" else TOOL_RESULT_CONTENT_BLOCKS_FIELD
        blocks = message.get(field)
        if isinstance(blocks, list) and any(isinstance(block, _Repeat) for block in blocks):
            result[index] = {**message, field: list(map(original_image_block, blocks))}
    return result


def _check_quick_chat_notes(messages: list[JsonObject]) -> None:
    """A limit or context hook may have removed the pixels but left their note."""
    for index, message in enumerate(messages):
        blocks = message.get("content")
        if message.get("role") != "user" or not isinstance(blocks, list):
            continue
        previous_id = None
        for position, block in enumerate(blocks):
            if not isinstance(block, dict):
                previous_id = None
                continue
            note = block.get("text")
            if isinstance(note, QuickChatNote) and note.screenshot_id != previous_id:
                if messages[index] is message:
                    messages[index] = {**message, "content": list(blocks)}
                messages[index]["content"][position] = {**block, "text": note.without_image()}
            data = block.get("base64")
            if isinstance(block, _Repeat):
                previous_id = block.screenshot_id
            elif isinstance(data, PixelExactImageData) and block.get("type") == "media":
                previous_id = data.screenshot_id
            else:
                previous_id = None


@dataclass(frozen=True)
class _RequestImage:
    message_index: int
    field: str
    block_index: int
    key: _ImageKey | None
    size: int
    batch: int
    screenshot: bool
    screenshot_id: str | None
    origin: str | None
    original_digest: bytes | None


@dataclass
class _VisibleImage:
    """One transmitted image and the exact matches now referring to it."""

    slots: list[_RequestImage]

    @property
    def latest(self) -> _RequestImage:
        return self.slots[-1]

    @property
    def keys(self) -> list[_ImageKey]:
        return [slot.key for slot in self.slots if slot.key is not None]

    @property
    def includes_user_image(self) -> bool:
        # A later Computer Use Frame can point at pixels supplied by Quick Chat.
        return any(slot.key is not None and slot.key[0] == "user" for slot in self.slots)

    def delivered(self, evidence: set[_ImageKey]) -> bool:
        return all(slot.key in evidence for slot in self.slots)


def _tool_origin(call: JsonObject, message: JsonObject) -> tuple[str | None, bool]:
    """Use the nearest assistant batch, since a Provider can reuse call ids."""
    name = call.get("name", message.get("name"))
    args = call.get("arguments")
    if name == CALL_TOOL_NAME and isinstance(args, dict):
        name, args = args.get("name"), args.get("arguments")
    if not isinstance(args, dict):
        args = {}
    if name == "read":
        path = args.get("path")
        return (path if isinstance(path, str) and path else None), False
    # Full frames carry a target. Without one, treat an ambiguous batch that
    # includes a zoom as intentional images. Older screenshots have no target.
    actions = args.get("actions")
    if (
        name == "computer_batch"
        and isinstance(actions, list)
        and any(isinstance(action, dict) and action.get("action") == "zoom" for action in actions)
    ):
        return None, False
    return None, name in ("computer", "computer_batch", "computer_apps") and args.get(
        "action"
    ) != "zoom"


def _request_images(
    messages: list[JsonObject], digests: dict[tuple[str, str], str]
) -> list[_RequestImage]:
    images: list[_RequestImage] = []
    active: dict[tuple[str, str], str] = {}
    calls: dict[str, JsonObject] = {}
    assistant = -1
    for message_index, message in enumerate(messages):
        role = message.get("role")
        if role == "assistant":
            assistant = message_index
            calls = {
                call["id"]: call
                for call in message.get("tool_calls") or ()
                if isinstance(call, dict) and isinstance(call.get("id"), str)
            }
        if role not in {"user", "tool"}:
            continue
        field = TOOL_RESULT_CONTENT_BLOCKS_FIELD if role == "tool" else "content"
        content = message.get(field)
        if not isinstance(content, list):
            continue
        call_id = message.get("tool_call_id")
        call = calls.get(call_id) if role == "tool" and isinstance(call_id, str) else None
        batch = assistant if call is not None else message_index
        path, computer = _tool_origin(call or {}, message) if role == "tool" else (None, False)
        for block_index, slot in enumerate(content):
            block = slot.original if isinstance(slot, _Repeat) else slot
            if not isinstance(block, dict) or block.get("type") != "media":
                continue
            data = block.get("base64")
            if not isinstance(data, str) or not str(block.get("media_type", "")).startswith(
                "image/"
            ):
                continue
            identity = message.get("id") or call_id
            key: _ImageKey | None = None
            if isinstance(identity, str) and identity:
                payload = (block["media_type"], data)
                digest = digests.get(payload)
                if digest is None:
                    digest = digests[payload] = image_payload_digest(*payload)
                active[payload] = digest
                key = (str(role), identity, block_index, digest)
            exact = data if isinstance(data, PixelExactImageData) else None
            target = exact.screenshot_target if exact else None
            shot_id = (
                slot.screenshot_id
                if isinstance(slot, _Repeat)
                else exact.screenshot_id
                if exact
                else None
            )
            if (
                not target
                or not shot_id
                or not is_safe_id(shot_id)
                or not (
                    shot_id in str(message.get("content"))
                    if role == "tool"
                    else any(
                        isinstance(part, dict) and shot_id in str(part.get("text", ""))
                        for part in content
                    )
                )
            ):
                target = shot_id = None
            images.append(
                _RequestImage(
                    message_index,
                    field,
                    block_index,
                    key,
                    len(data),
                    batch,
                    computer or bool(target),
                    shot_id,
                    target or path,
                    data.original_digest if isinstance(data, OriginalImageData) else None,
                )
            )
    digests.clear()
    digests.update(active)
    return images


def _visible_images(images: list[_RequestImage]) -> list[_VisibleImage]:
    """Match only unchanged reads and identified screenshots outside comparisons."""
    batches = Counter(image.batch for image in images)
    visible: list[_VisibleImage] = []
    prior: dict[tuple[bool, str], _VisibleImage] = {}
    for image in images:
        if image.origin and image.key is not None:
            origin = (image.screenshot, image.origin)
            earlier = prior.get(origin)
            if (
                earlier is not None
                and batches[image.batch] == 1
                and earlier.latest.key is not None
                and earlier.latest.key[3] == image.key[3]
                and (image.screenshot_id or image.original_digest is not None)
                and earlier.latest.original_digest == image.original_digest
            ):
                earlier.slots.append(image)
                continue
            prior[origin] = item = _VisibleImage([image])
        else:
            item = _VisibleImage([image])
        visible.append(item)
    return visible


def _retirement_addresses(pin: JsonObject | None) -> set[_ImageAddress]:
    entries = pin.get("images") if isinstance(pin, dict) else None
    if not isinstance(entries, list):
        return set()
    return {
        (entry[0], entry[1], entry[2])
        for entry in entries
        if isinstance(entry, list)
        and len(entry) == 3
        and isinstance(entry[0], str)
        and isinstance(entry[1], str)
        and isinstance(entry[2], int)
    }


def _image_keys(pin: JsonObject | None, field_name: str = "images") -> set[_ImageKey]:
    entries = pin.get(field_name) if isinstance(pin, dict) else None
    if not isinstance(entries, list):
        return set()
    return {
        (entry[0], entry[1], entry[2], entry[3])
        for entry in entries
        if isinstance(entry, list)
        and len(entry) == 4
        and isinstance(entry[0], str)
        and isinstance(entry[1], str)
        and isinstance(entry[2], int)
        and not isinstance(entry[2], bool)
        and isinstance(entry[3], str)
    }


def _deliveries(pin: JsonObject | None) -> _Deliveries:
    views: _Deliveries = {}
    if primary := _image_keys(pin):
        views[None] = primary
    temporary = pin.get("temporary_routes") if pin else None
    if isinstance(temporary, dict):
        for route in temporary:
            if isinstance(route, str) and (keys := _image_keys(temporary, route)):
                views[route] = keys
    return views


def _delivery_pin(views: _Deliveries) -> JsonObject:
    pin: JsonObject = {"images": [list(key) for key in sorted(views.get(None, ()))]}
    temporary = {
        route: [list(key) for key in sorted(keys)]
        for route, keys in views.items()
        if route is not None
    }
    if temporary:
        pin["temporary_routes"] = temporary
    return pin


def _retained_deliveries(views: _Deliveries, messages: list[JsonObject]) -> _Deliveries:
    """Keep evidence only for messages retained in the active request."""
    identities = {
        (message.get("role"), message.get("id") or message.get("tool_call_id"))
        for message in messages
        if message.get("role") in {"user", "tool"}
        and isinstance(message.get("id") or message.get("tool_call_id"), str)
    }
    return {
        route: kept
        for route, keys in views.items()
        if (kept := {key for key in keys if key[:2] in identities})
    }


def retain_delivery_pin(pin: JsonObject | None, messages: list[JsonObject]) -> JsonObject | None:
    views = _retained_deliveries(_deliveries(pin), messages)
    return _delivery_pin(views) if views else None


def _image_omission_route(
    pin: JsonObject, model_reference: str | None, history: Sequence[ChatMessage]
) -> str | None:
    """Identify the route that imposed the unseen omissions."""
    route = pin.get("deferred_route")
    if model_reference is None:
        return route if isinstance(route, str) else None
    bare, _, connection = model_reference.rpartition("::")
    if isinstance(route, str):
        # A previous upgrade may have had only the public Model to record.
        return model_reference if route == bare else route
    # Older pins lack an exact route. Compare only what the last accepted
    # Assistant turn recorded, since a public Model can omit its Connection.
    for message in reversed(history):
        if message.role != "assistant" or message.interrupted or not message.model:
            continue
        if message.reasoning_scope:
            return message.reasoning_scope
        if message.model in (bare, f"{bare}::{connection.partition(':')[0]}"):
            return model_reference
        return message.model
    return model_reference


@dataclass
class RequestImageBudget:
    """Which images a Session's requests still carry, shared by rebuilds and fallback.

    A large upload can retire older delivered Tool batches. A hard Provider
    limit can also force out recent images, user images and finally unseen
    images. References to unchanged images remain valid only while the matching
    pixels are present.

    The retired addresses and payload hashes persist in the Session's prompt epoch
    (``PINNED_IMAGE_RETIREMENT_SLOT``), so later Runs render the same notes,
    and Compaction starts over. Exact image keys acknowledged by a successful
    response persist separately, including across Compaction; an image without
    that evidence stays fresh (``record_delivered``).

    Projection is pure unless remember=True is used on the live request view.
    """

    _deliveries_by_route: _Deliveries = field(default_factory=dict)
    _delivered: set[_ImageKey] = field(default_factory=set)
    _omissions: dict[_ImageKey, _Omission] = field(default_factory=dict)
    can_read_files: bool = False
    _read_hints: set[_ImageKey] = field(default_factory=set)
    _restored: bool = False
    _model_reference: str | None = None
    _deferred_route: str | None = None
    # A temporary Model can need a stricter limit or fit images the primary
    # deferred. Retain its own view without changing the Session's default.
    _primary_pin: JsonObject | None = None
    _temporary_routes: dict[str, JsonObject] = field(default_factory=dict)
    _unsaved: bool = False
    _unsaved_delivery: bool = False
    _digests: dict[tuple[str, str], str] = field(default_factory=dict, repr=False, compare=False)

    def restored_for(self, model_reference: str | None) -> bool:
        # A rebuild without an explicit target keeps the in-flight budget.
        return self._restored and (
            model_reference is None or self._model_reference == model_reference
        )

    def restore(
        self,
        retirement_pin: JsonObject | None,
        delivery_pin: JsonObject | None,
        *,
        model_reference: str | None = None,
        temporary_route: bool = False,
        history: Sequence[ChatMessage] = (),
    ) -> None:
        """Start from committed evidence, discarding speculative limits on fallback."""
        self._restored = True
        self._model_reference = model_reference
        self._deferred_route = model_reference
        self._unsaved = self._unsaved_delivery = False
        self._deliveries_by_route = _deliveries(delivery_pin)
        self._delivered = set().union(*self._deliveries_by_route.values())
        self._omissions.clear()
        self._read_hints.clear()
        routes = retirement_pin.get("temporary_routes") if retirement_pin else None
        self._temporary_routes = (
            {ref: pin for ref, pin in routes.items() if isinstance(pin, dict)}
            if isinstance(routes, dict)
            else {}
        )
        self._primary_pin = None
        if temporary_route and model_reference:
            self._primary_pin = retirement_pin or {}
            retirement_pin = self._temporary_routes.get(model_reference, retirement_pin)
        if retirement_pin is None:
            return
        if retirement_pin.get("deferred") or retirement_pin.get("too_large"):
            self._deferred_route = _image_omission_route(retirement_pin, model_reference, history)
            # Preserve the last known route before a text-only reply replaces
            # the Assistant turn that identified it.
            if self._deferred_route and "deferred_route" not in retirement_pin:
                self._unsaved = True
        for reason in _Omission:
            keys = _image_keys(retirement_pin, reason.value)
            self._omissions.update(dict.fromkeys(keys, reason))
        if "payloads" not in retirement_pin:
            # Legacy pins recorded only addresses. Delivery evidence identifies
            # the old bytes; without it an image must be delivered afresh.
            addresses = _retirement_addresses(retirement_pin)
            self._omissions.update(
                {key: _Omission.DELIVERED for key in self._delivered if key[:3] in addresses}
            )
            if addresses:
                self._unsaved = True
        if "read_hints" in retirement_pin:
            self._read_hints = _image_keys(retirement_pin, "read_hints") & self._omissions.keys()
        elif self._omissions:
            # Older pins chose the hint at render time. Freeze their current wording.
            if self.can_read_files:
                self._read_hints.update(self._omissions)
            self._unsaved = True

        if self._primary_pin is retirement_pin and self._unsaved:
            # Upgrade a legacy Session view before a temporary reply can
            # replace the Assistant that identified its route.
            self._primary_pin = self._encode_omissions()

    def new_epoch(
        self,
        delivery_pin: JsonObject | None,
        *,
        model_reference: str | None = None,
        temporary_route: bool = False,
    ) -> RequestImageBudget:
        """Project a fresh epoch without changing this epoch's retirement state."""
        budget = RequestImageBudget(can_read_files=self.can_read_files)
        budget.restore(
            None, delivery_pin, model_reference=model_reference, temporary_route=temporary_route
        )
        for route, keys in self._deliveries_by_route.items():
            budget._deliveries_by_route.setdefault(route, set()).update(keys)
        budget._delivered.update(self._delivered)
        return budget

    @property
    def has_unsaved_pins(self) -> bool:
        return self._unsaved or self._unsaved_delivery

    def take_unsaved_pin(self) -> JsonObject | None:
        """Return the pin value once new retirements need persisting, else ``None``."""
        if not self._unsaved:
            return None
        self._unsaved = False
        pin = self._encode_omissions()
        if self._primary_pin is not None and self._model_reference:
            self._temporary_routes[self._model_reference] = pin
            pin = dict(self._primary_pin)
        if self._temporary_routes:
            pin["temporary_routes"] = dict(self._temporary_routes)
        return pin

    def _encode_omissions(self) -> JsonObject:
        retired = {
            key[:3] for key, reason in self._omissions.items() if reason is _Omission.DELIVERED
        }
        pin: JsonObject = {
            "images": [list(address) for address in sorted(retired)],
            "read_hints": [list(key) for key in sorted(self._read_hints)],
            **{
                reason.value: [
                    list(key) for key in sorted(self._omissions) if self._omissions[key] is reason
                ]
                for reason in _Omission
            },
        }
        if self._deferred_route and (pin["deferred"] or pin["too_large"]):
            pin["deferred_route"] = self._deferred_route
        return pin

    def take_unsaved_delivery_pin(self) -> JsonObject | None:
        """Return acknowledged keys when new delivery evidence needs persisting."""
        if not self._unsaved_delivery:
            return None
        self._unsaved_delivery = False
        return _delivery_pin(self._deliveries_by_route)

    def delivered_images(self, messages: list[JsonObject]) -> list[_VisibleImage]:
        """Visible images and their exact matches, newest occurrence last."""
        visible = _visible_images(
            [
                slot
                for slot in _request_images(messages, self._digests)
                if slot.key not in self._omissions
            ]
        )
        return sorted(
            (item for item in visible if item.delivered(self._delivered)),
            key=lambda item: item.latest.message_index,
        )

    def is_retired(self, key: _ImageKey) -> bool:
        return self._omissions.get(key) is _Omission.DELIVERED

    def _remember_omission(self, key: _ImageKey, reason: _Omission) -> None:
        # A later Tool-change note must not rewrite earlier image notices.
        self._omissions[key] = reason
        if self.can_read_files and reason is not _Omission.TOO_LARGE:
            self._read_hints.add(key)
        self._unsaved = True

    def retire(self, keys: list[_ImageKey]) -> bool:
        """Retire delivered images for this epoch; whether any was not retired yet."""
        changed = False
        for key in keys:
            if key in self._delivered and key not in self._omissions:
                self._remember_omission(key, _Omission.DELIVERED)
                changed = True
        return changed

    def can_retire(self, messages: list[JsonObject]) -> bool:
        return bool(self._delivered) and bool(self.delivered_images(messages))

    def reduce_upload(
        self,
        messages: list[JsonObject],
        *,
        size_bytes: int,
        target_bytes: int,
        image_sizes: tuple[int, ...] = (),
    ) -> list[JsonObject] | None:
        """Trim a large full upload once, keeping comparisons and recent Tool work intact.

        Use the measured body and transmitted base64 sizes, including any format
        changes the Adapter made. If a wire override changed the number of images,
        fall back to the prepared image lengths. The target is best effort.
        """
        if not self._delivered or size_bytes <= target_bytes:
            return None
        images = [
            slot
            for slot in _request_images(messages, self._digests)
            if slot.key not in self._omissions
        ]
        tool_batches = {
            slot.batch for slot in images if slot.field == TOOL_RESULT_CONTENT_BLOCKS_FIELD
        }
        if len(tool_batches) <= 2:
            return None
        recent = set(sorted(tool_batches)[-2:])
        # Imported or forked history can reuse a message id. A pin at an
        # ambiguous address would silently remove pixels in another batch too.
        occurrences = Counter(slot.key for slot in images)
        visible = _visible_images(images)
        if len(image_sizes) != len(visible):
            image_sizes = tuple(item.latest.size for item in visible)

        # Each reference occupies a single-image batch. Keep it with its source
        # and protect the whole source comparison if a recent read points at it.
        batches: dict[int, list[tuple[_VisibleImage, int]]] = {}
        for item, size in zip(visible, image_sizes, strict=True):
            batches.setdefault(item.slots[0].batch, []).append((item, size))

        priority = _retirement_priority(visible)
        eligible = []
        for batch in batches.values():
            if any(
                item.includes_user_image
                or not item.delivered(self._delivered)
                or any(slot.batch in recent or occurrences[slot.key] > 1 for slot in item.slots)
                for item, _ in batch
            ):
                continue
            # A duplicate beside a unique file should not retire the file early.
            eligible.append((max(priority(item) for item, _ in batch), batch))

        keys = []
        for _, batch in sorted(eligible, key=lambda entry: entry[0]):
            for item, size in batch:
                keys.extend(item.keys)
                size_bytes -= size
            if size_bytes <= target_bytes:
                break
        return self.project(messages) if self.retire(keys) else None

    def record_delivered(self, messages: list[JsonObject]) -> None:
        delivered: set[_ImageKey] = set()
        for image in _request_images(messages, self._digests):
            block = messages[image.message_index][image.field][image.block_index]
            # An accepted reference acknowledges the same pixels at both slots
            # only if the matching source was actually in the sent prefix.
            if isinstance(block, _Repeat) and block.source not in delivered:
                continue
            if image.key is not None:
                delivered.add(image.key)
        if not delivered and not self._delivered:
            return
        if (
            delivered
            and self._primary_pin is not None
            and self._model_reference not in self._temporary_routes
        ):
            # Even an unrestricted view must survive the primary retiring images later.
            self._unsaved = True
        updated = _retained_deliveries(self._deliveries_by_route, messages)
        if delivered:
            # One payload per address and route bounds hook changes. A temporary
            # WebP conversion must not displace a previously acknowledged PNG.
            route = self._model_reference if self._primary_pin is not None else None
            addresses = {key[:3] for key in delivered}
            prior = updated.get(route, set())
            updated[route] = {key for key in prior if key[:3] not in addresses} | delivered
        if updated != self._deliveries_by_route:
            self._deliveries_by_route = updated
            self._delivered = set().union(*updated.values())
            self._unsaved_delivery = True

    def project(
        self,
        messages: list[JsonObject],
        *,
        image_limit: int | None = None,
        request_limit: ProviderImageLimitError | None = None,
        remember: bool = False,
    ) -> list[JsonObject]:
        """Apply retirements and keep the request within *image_limit* images."""
        return self._project(
            messages, image_limit=image_limit, request_limit=request_limit, remember=remember
        )

    def shrink(
        self,
        messages: list[JsonObject],
        *,
        max_bytes: int | None,
        size_bytes: int | None = None,
        image_digest: str | None = None,
        image_limit: int | None = None,
    ) -> list[JsonObject]:
        """Retire delivered images first, then omit a fresh suffix on further rejection.

        Recheck the actual body after each reduction.
        """
        return self._project(
            messages,
            image_limit=image_limit,
            remember=True,
            shrink=True,
            max_bytes=max_bytes,
            size_bytes=size_bytes,
            image_digest=image_digest,
        )

    def _project(
        self,
        messages: list[JsonObject],
        *,
        image_limit: int | None,
        remember: bool,
        request_limit: ProviderImageLimitError | None = None,
        shrink: bool = False,
        max_bytes: int | None = None,
        size_bytes: int | None = None,
        image_digest: str | None = None,
    ) -> list[JsonObject]:
        images = _request_images(messages, self._digests)
        omissions = self._omissions
        # A text-only fallback never tests the new route's image limits. Keep
        # the previous route's decisions until a route actually carries images.
        if images and self._model_reference and self._model_reference != self._deferred_route:
            omissions = {
                key: reason for key, reason in omissions.items() if reason is _Omission.DELIVERED
            }
            if remember:
                self._omissions = omissions
                self._read_hints.intersection_update(omissions)
                self._deferred_route = self._model_reference
                self._unsaved = True
        active = [image for image in images if image.key not in omissions]
        visible = _visible_images(active)
        trigger_digests: tuple[str, ...] = ()
        if request_limit is not None:
            if request_limit.request_only and (image_limit is None or len(visible) <= image_limit):
                trigger_digests = request_limit.trigger_digests
            image_limit = min(image_limit or request_limit.max_images, request_limit.max_images)
        selected: dict[_RequestImage, _Omission] = {}
        if shrink or (image_limit is not None and len(visible) > image_limit):
            selected = _pressure_omissions(
                visible, self._delivered, image_limit, max_bytes, size_bytes, image_digest
            )
            if trigger_digests:
                selected = _conditional_omissions(
                    visible, self._delivered, trigger_digests, selected
                )
            # A single-image rejection can leave just one member of a comparison.
            # Match against the same surviving slots a replay of these pins sees.
            visible = _visible_images([image for image in active if image not in selected])
            if remember:
                for image, selected_reason in selected.items():
                    if image.key is not None:
                        self._remember_omission(image.key, selected_reason)

        repeats = {slot: item.slots[0] for item in visible for slot in item.slots[1:]}
        result = list(messages)
        for image in images:
            reason = selected.get(image)
            if reason is None and image.key is not None:
                reason = omissions.get(image.key)
            index, field_name = image.message_index, image.field
            blocks = result[index][field_name]
            block = blocks[image.block_index]
            replacement: JsonObject
            source = repeats.get(image)
            if reason is not None:
                # A hook's image need not be file-backed. SSH cannot access server files.
                following = image.block_index + 1
                suggest_read = (
                    image.key in self._read_hints
                    if image.key is not None and image.key in omissions
                    else self.can_read_files
                )
                can_read = (
                    suggest_read
                    and following < len(blocks)
                    and isinstance(blocks[following], dict)
                    and "Path: " in str(blocks[following].get("text", ""))
                )
                replacement = {"type": "text", "text": reason.note(can_read)}
            elif source is not None and source.key is not None:
                if isinstance(block, _Repeat) and block.source == source.key:
                    continue
                source_block = result[source.message_index][source.field][source.block_index]
                replacement = _Repeat(
                    block,
                    source.key,
                    source_block["base64"],
                    source.screenshot_id,
                    image.screenshot_id,
                )
            else:
                replacement = original_image_block(block)
                if image.origin and not image.screenshot and image.key is not None:
                    data = replacement["base64"]
                    tagged = ReadImageData.tag(data, image.key[3])
                    if tagged is not data:
                        replacement = {**replacement, "base64": tagged}
            if replacement is not block:
                if result[index] is messages[index]:
                    result[index] = {**messages[index], field_name: list(blocks)}
                result[index][field_name][image.block_index] = replacement
        _check_quick_chat_notes(result)
        return result


def _conditional_omissions(
    visible: list[_VisibleImage],
    evidence: set[_ImageKey],
    trigger_digests: tuple[str, ...],
    ordinary: dict[_RequestImage, _Omission],
) -> dict[_RequestImage, _Omission]:
    """Prefer retiring only previously delivered triggers if that keeps more prefix."""
    # Count transmitted images, not references. The first slot holds the pixels.
    lost = [index for index, item in enumerate(visible) if item.slots[0] in ordinary]
    if len(trigger_digests) > len(lost):
        return ordinary
    remaining = Counter(trigger_digests)
    triggers: list[int] = []
    for index, item in enumerate(visible):
        key = item.slots[0].key
        if key is not None and key[3] in remaining:
            if not item.delivered(evidence):
                return ordinary
            remaining[key[3]] -= 1
            triggers.append(index)
    # A wire override or ambiguous extra copy may defeat exact matching.
    if any(remaining.values()):
        return ordinary
    if triggers[0] < lost[0] or (triggers[0] == lost[0] and len(triggers) == len(lost)):
        return ordinary
    return {slot: _Omission.DELIVERED for index in triggers for slot in visible[index].slots}


def _retirement_priority(
    visible: list[_VisibleImage],
) -> Callable[[_VisibleImage], tuple[int, int]]:
    """Rank delivered images for both upload reduction and hard Provider limits."""
    # When the same pixels occur in multiple Results preserve the newest copy.
    newest: dict[tuple[bytes, str], _VisibleImage] = {}
    for item in sorted(visible, key=lambda group: group.latest.message_index):
        slot = item.latest
        if slot.original_digest is not None and slot.key is not None:
            newest[slot.original_digest, slot.key[3]] = item

    def priority(item: _VisibleImage) -> tuple[int, int]:
        slot = item.latest
        assert slot.key is not None
        duplicate = (
            slot.original_digest is not None
            and newest[slot.original_digest, slot.key[3]] is not item
        )
        if duplicate:
            return 0, slot.message_index
        if item.includes_user_image:
            return 3, slot.message_index
        return (1 if slot.screenshot else 2), slot.message_index

    return priority


def _pressure_omissions(
    visible: list[_VisibleImage],
    evidence: set[_ImageKey],
    image_limit: int | None,
    max_bytes: int | None,
    size_bytes: int | None,
    image_digest: str | None,
) -> dict[_RequestImage, _Omission]:
    """Free the measured excess plus room for a similar step, capped at 1/8."""
    omitted: dict[_RequestImage, _Omission] = {}

    def omit(item: _VisibleImage, unseen: _Omission) -> None:
        for slot in item.slots:
            omitted[slot] = _Omission.DELIVERED if slot.key in evidence else unseen

    if image_digest is not None:
        for item in visible:
            if item.latest.key is not None and item.latest.key[3] == image_digest:
                omit(item, _Omission.TOO_LARGE)
        return omitted

    counting = image_limit is not None and len(visible) > image_limit

    def cost(item: _VisibleImage) -> int:
        return 1 if counting else item.latest.size

    # Repeated pixels with a fresh observation are still needed in this request.
    delivered = [item for item in visible if item.delivered(evidence)]
    fresh = [item for item in visible if not item.delivered(evidence)]
    total = sum(map(cost, visible))
    limit = image_limit if counting else max_bytes
    if limit is None:
        # A gateway 413 supplies no ceiling. Make progress in bounded batches.
        excess = max(1, (total + 4) // 5) if delivered else 1
        reserve = 0
    else:
        measured = total if counting or size_bytes is None else size_bytes
        excess = max(1, measured - limit)
        incoming = sum(map(cost, fresh)) or total // max(1, len(visible))
        reserve = min(incoming, max(int(limit >= 4), limit // 8))

    priority = _retirement_priority(visible)
    last_tier = -1
    for item in sorted(delivered, key=priority):
        tier = priority(item)[0]
        if excess <= 0 and (
            tier != last_tier
            or tier == 3
            or reserve + excess <= 0
            or cost(item) > max(limit // 4 if limit else 0, reserve + excess)
        ):
            break
        omit(item, _Omission.DELIVERED)
        excess -= cost(item)
        last_tier = tier
    # Always remeasure the body before withholding any fresh payload.
    if excess > 0 and (counting or not delivered):
        if not counting and len(fresh) == 1:
            omit(fresh[0], _Omission.TOO_LARGE)
        else:
            for item in reversed(fresh if counting else fresh[1:]):
                omit(item, _Omission.DEFERRED)
                excess -= cost(item)
                if excess <= 0:
                    break
    return omitted


def limit_request_images(
    messages: list[JsonObject],
    *,
    budget: RequestImageBudget | None = None,
    image_limit: int | None = None,
    remember: bool = False,
) -> list[JsonObject]:
    """Apply the Session's image retirements and the route's image-count limit."""
    return (budget if budget is not None else RequestImageBudget()).project(
        messages, image_limit=image_limit, remember=remember
    )

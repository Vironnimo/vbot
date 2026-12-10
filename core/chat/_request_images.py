"""Run-local request image admission and prompt-epoch retirement."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum

from core.attachments.images import image_payload_digest
from core.chat.messages import JsonObject
from core.providers.adapter import TOOL_RESULT_CONTENT_BLOCKS_FIELD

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


@dataclass(frozen=True)
class _RequestImage:
    message_index: int
    field: str
    block_index: int
    key: _ImageKey | None
    size: int


def _request_images(
    messages: list[JsonObject], digests: dict[tuple[str, str], str]
) -> list[_RequestImage]:
    images: list[_RequestImage] = []
    active: dict[tuple[str, str], str] = {}
    for message_index, message in enumerate(messages):
        role = message.get("role")
        if role not in {"user", "tool"}:
            continue
        field = TOOL_RESULT_CONTENT_BLOCKS_FIELD if role == "tool" else "content"
        content = message.get(field)
        if not isinstance(content, list):
            continue
        for block_index, block in enumerate(content):
            if (
                isinstance(block, dict)
                and block.get("type") == "media"
                and str(block.get("media_type", "")).startswith("image/")
                and isinstance(block.get("base64"), str)
            ):
                identity = message.get("id") or message.get("tool_call_id")
                key: _ImageKey | None = None
                if isinstance(identity, str) and identity:
                    # Both inputs are immutable strings. Keep their references only
                    # for this request, including when a hook replaces the pixels.
                    payload = (block["media_type"], block["base64"])
                    digest = digests.get(payload)
                    if digest is None:
                        digest = digests[payload] = image_payload_digest(*payload)
                    active[payload] = digest
                    key = (str(role), identity, block_index, digest)
                images.append(
                    _RequestImage(message_index, field, block_index, key, len(block["base64"]))
                )
    digests.clear()
    digests.update(active)
    return images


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


def retain_delivery_pin(pin: JsonObject | None, messages: list[JsonObject]) -> JsonObject | None:
    """Keep evidence only for messages retained in the active request."""
    identities = {
        (message.get("role"), message.get("id") or message.get("tool_call_id"))
        for message in messages
        if message.get("role") in {"user", "tool"}
        and isinstance(message.get("id") or message.get("tool_call_id"), str)
    }
    kept = sorted(key for key in _image_keys(pin) if key[:2] in identities)
    return {"images": [list(key) for key in kept]} if kept else None


@dataclass
class RequestImageBudget:
    """Which images a Session's requests still carry, shared by rebuilds and fallback.

    Every image stays in every request until a Provider limit forces room: a
    documented image count (``image_limit``) or a rejected body size. Then the
    oldest delivered images are retired until the request holds at most half
    that limit, so retirements stay rare and the request prefix before the
    oldest retired image stays cached. When even the new images do not fit,
    omit them from the end, without acknowledging them as delivered.

    The retired addresses and payload hashes persist in the Session's prompt epoch
    (``PINNED_IMAGE_RETIREMENT_SLOT``), so later Runs render the same notes,
    and Compaction starts over. Exact image keys acknowledged by a successful
    response persist separately, including across Compaction; an image without
    that evidence stays fresh (``record_delivered``).

    Projection is pure unless remember=True is used on the live request view.
    """

    _delivered: set[_ImageKey] = field(default_factory=set)
    _omissions: dict[_ImageKey, _Omission] = field(default_factory=dict)
    can_read_files: bool = False
    _restored: bool = False
    _unsaved: bool = False
    _unsaved_delivery: bool = False
    _digests: dict[tuple[str, str], str] = field(default_factory=dict, repr=False, compare=False)

    @property
    def restored(self) -> bool:
        return self._restored

    def restore(
        self,
        retirement_pin: JsonObject | None,
        delivery_pin: JsonObject | None,
    ) -> None:
        """Restore retired addresses and exact acknowledged image keys."""
        self._restored = True
        self._delivered.update(_image_keys(delivery_pin))
        for reason in _Omission:
            self._omissions.update(dict.fromkeys(_image_keys(retirement_pin, reason.value), reason))
        if retirement_pin is not None and "payloads" not in retirement_pin:
            # Legacy pins recorded only addresses. Delivery evidence identifies
            # the old bytes; without it an image must be delivered afresh.
            addresses = _retirement_addresses(retirement_pin)
            self._omissions.update(
                {key: _Omission.DELIVERED for key in self._delivered if key[:3] in addresses}
            )
            if addresses:
                self._unsaved = True

    def new_epoch(self, delivery_pin: JsonObject | None) -> RequestImageBudget:
        """Project a fresh epoch without changing this epoch's retirement state."""
        budget = RequestImageBudget(can_read_files=self.can_read_files)
        budget.restore(None, delivery_pin)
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
        retired = {
            key[:3] for key, reason in self._omissions.items() if reason is _Omission.DELIVERED
        }
        return {
            "images": [list(address) for address in sorted(retired)],
            **{
                reason.value: [
                    list(key) for key in sorted(self._omissions) if self._omissions[key] is reason
                ]
                for reason in _Omission
            },
        }

    def take_unsaved_delivery_pin(self) -> JsonObject | None:
        """Return acknowledged keys when new delivery evidence needs persisting."""
        if not self._unsaved_delivery:
            return None
        self._unsaved_delivery = False
        return {"images": [list(key) for key in sorted(self._delivered)]}

    def delivered_images(self, messages: list[JsonObject]) -> list[tuple[_ImageKey, int]]:
        """Delivered images of *messages* in request order, with their message index."""
        return [
            (image.key, image.message_index)
            for image in _request_images(messages, self._digests)
            if image.key is not None and image.key in self._delivered
        ]

    def is_retired(self, key: _ImageKey) -> bool:
        return self._omissions.get(key) is _Omission.DELIVERED

    def retire(self, keys: list[_ImageKey]) -> bool:
        """Retire delivered images for this epoch; whether any was not retired yet."""
        changed = False
        for key in keys:
            if key in self._delivered and key not in self._omissions:
                self._omissions[key] = _Omission.DELIVERED
                changed = self._unsaved = True
        return changed

    def can_retire(self, messages: list[JsonObject]) -> bool:
        return bool(self._delivered) and any(
            image.key in self._delivered and image.key not in self._omissions
            for image in _request_images(messages, self._digests)
        )

    def record_delivered(self, messages: list[JsonObject]) -> None:
        delivered = {image.key for image in _request_images(messages, self._digests) if image.key}
        if not delivered and not self._delivered:
            return
        retained = retain_delivery_pin({"images": [list(key) for key in self._delivered]}, messages)
        # A hook or conversion can change pixels at one address. Only its latest
        # delivered payload needs evidence, so repeated changes cannot grow the pin.
        addresses = {key[:3] for key in delivered}
        prior = {key for key in _image_keys(retained) if key[:3] not in addresses}
        updated = prior | delivered
        if updated != self._delivered:
            self._delivered = updated
            self._unsaved_delivery = True

    def project(
        self,
        messages: list[JsonObject],
        *,
        image_limit: int | None = None,
        remember: bool = False,
    ) -> list[JsonObject]:
        """Apply retirements and keep the request within *image_limit* images."""
        return self._project(messages, image_limit=image_limit, remember=remember)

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

        Retires the oldest delivered images until the image data takes at most
        half of *max_bytes*, or half of its current size when the limit is
        unknown. Recheck the actual body after each reduction.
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
        shrink: bool = False,
        max_bytes: int | None = None,
        size_bytes: int | None = None,
        image_digest: str | None = None,
    ) -> list[JsonObject]:
        if image_limit is None and not shrink and not self._omissions:
            return list(messages)
        images = _request_images(messages, self._digests)
        active = [image for image in images if image.key not in self._omissions]
        selected: dict[_RequestImage, _Omission] = {}
        if shrink or (image_limit is not None and len(active) > image_limit):
            delivered = [image for image in active if image.key in self._delivered]
            fresh = [image for image in active if image.key not in self._delivered]
            if image_digest is not None:
                # One replacement exceeded a per-image ceiling, not the body limit.
                for image in active:
                    if image.key is not None and image.key[3] == image_digest:
                        selected[image] = (
                            _Omission.DELIVERED
                            if image.key in self._delivered
                            else _Omission.TOO_LARGE
                        )
            elif image_limit is not None and len(active) > image_limit:
                remaining = max(image_limit // 2, len(fresh))
                selected.update(
                    dict.fromkeys(delivered[: len(active) - remaining], _Omission.DELIVERED)
                )
                selected.update(dict.fromkeys(fresh[image_limit:], _Omission.DEFERRED))
            elif shrink:
                selected = _body_omissions(delivered, fresh, max_bytes, size_bytes)
            if remember:
                # A hook can supply blocks without a stable message identity.
                # Omit those occurrences for this request only.
                for image, selected_reason in selected.items():
                    if image.key is not None:
                        self._omissions[image.key] = selected_reason
                        self._unsaved = True

        result = list(messages)
        for image in images:
            reason = selected.get(image)
            if reason is None and image.key is not None:
                reason = self._omissions.get(image.key)
            if reason is None:
                continue
            index, field_name = image.message_index, image.field
            if result[index] is messages[index]:
                result[index] = {**messages[index], field_name: list(messages[index][field_name])}
            blocks = result[index][field_name]
            # Resolved attachments are followed by their path note. Hook media
            # need not be file-backed, and SSH cannot access server files.
            following = image.block_index + 1
            can_read = (
                self.can_read_files
                and following < len(blocks)
                and isinstance(blocks[following], dict)
                and "Path: " in str(blocks[following].get("text", ""))
            )
            blocks[image.block_index] = {"type": "text", "text": reason.note(can_read)}
        return result


def _body_omissions(
    delivered: list[_RequestImage],
    fresh: list[_RequestImage],
    max_bytes: int | None,
    size_bytes: int | None,
) -> dict[_RequestImage, _Omission]:
    """Recheck the exact body after making room, before withholding any new images."""
    if delivered:
        remaining = sum(image.size for image in delivered) + sum(image.size for image in fresh)
        target = (max_bytes if max_bytes is not None else remaining) // 2
        retired = {}
        for image in delivered:
            retired[image] = _Omission.DELIVERED
            remaining -= image.size
            if remaining <= target:
                break
        return retired
    if len(fresh) <= 1:
        return dict.fromkeys(fresh, _Omission.TOO_LARGE)
    # Avoid rebuilding a huge known overflow once per image. The actual wire
    # may pack images more tightly. For an unknown 413 remove just the last one.
    excess = size_bytes - max_bytes if size_bytes and max_bytes else 0
    start = len(fresh)
    while start > 1:
        start -= 1
        excess -= fresh[start].size
        if excess <= 0:
            break
    return dict.fromkeys(fresh[start:], _Omission.DEFERRED)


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

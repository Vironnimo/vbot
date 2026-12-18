"""Provider limits retire delivered images before deferring unseen images."""

from __future__ import annotations

from copy import deepcopy

import pytest

from core.attachments.images import OriginalImageData, PixelExactImageData, image_payload_digest
from core.chat._request_images import expand_repeated_images, retain_delivery_pin
from core.chat.messages import ChatMessage
from core.chat.wire_shaping import RequestImageBudget, limit_request_images
from core.providers.adapter import TOOL_RESULT_CONTENT_BLOCKS_FIELD
from core.providers.errors import ProviderImageLimitError


def _resolved_image_result(index: int, encoded: str = "AAAA") -> dict:
    return {
        "role": "tool",
        "tool_call_id": f"call-{index}",
        "content": f"result-{index}",
        TOOL_RESULT_CONTENT_BLOCKS_FIELD: [
            {"type": "media", "media_type": "image/png", "base64": encoded},
            {"type": "text", "text": f"path-{index}"},
        ],
    }


def _as_user_message(message: dict) -> dict:
    message["role"] = "user"
    message["content"] = message.pop(TOOL_RESULT_CONTENT_BLOCKS_FIELD)
    return message


def _native_image_calls(messages: list[dict]) -> list[str]:
    return [
        message["tool_call_id"]
        for message in messages
        if any(
            block.get("type") == "media" and block.get("media_type") == "image/png"
            for block in message.get(TOOL_RESULT_CONTENT_BLOCKS_FIELD, [])
        )
    ]


def test_without_a_limit_every_image_stays_and_the_request_prefix_is_stable() -> None:
    # Keep a 200 MiB logical request without allocating 200 copies of the same pixels.
    encoded = "A" * (1024 * 1024)
    source = [_resolved_image_result(index, encoded) for index in range(200)]
    source.insert(2, {"role": "assistant", "content": "inspection findings"})
    before = deepcopy(source)

    bounded = limit_request_images(source)

    assert bounded == before
    assert source == before
    # A later text-only Tool step and a re-read append without rewriting the prefix.
    grown = limit_request_images(
        [
            *bounded,
            {"role": "assistant", "tool_calls": [{"id": "text", "name": "read", "arguments": {}}]},
            {"role": "tool", "tool_call_id": "text", "content": "notes"},
            _resolved_image_result(0),
        ]
    )
    assert grown[: len(bounded)] == bounded
    assert _native_image_calls(grown) == [*[f"call-{index}" for index in range(200)], "call-0"]


def test_count_limit_makes_room_for_another_step_and_protects_user_images() -> None:
    budget = RequestImageBudget()
    original = [_resolved_image_result(i) for i in range(10)]
    original[0] = _as_user_message({**original[0], "id": "reference"})
    budget.record_delivered(original)
    expanded = [*original, _resolved_image_result(10)]

    bounded = budget.project(expanded, image_limit=10, remember=True)

    # One over the limit, one more slot for the next step.
    assert _native_image_calls(bounded) == [f"call-{i}" for i in range(3, 11)]
    assert bounded[0] == original[0]
    assert _native_image_calls(original) == [f"call-{i}" for i in range(1, 10)]
    budget.record_delivered(bounded)
    continued = budget.project([*bounded, _resolved_image_result(11)], image_limit=10)
    assert continued[: len(bounded)] == bounded
    # Attachment resolution restores retired pixels in every rebuild; the budget
    # keeps their notes even without pressure or a limit.
    assert budget.project(expanded) == bounded


@pytest.mark.parametrize(
    ("triggers", "kept"),
    [
        ((0,), [1, 2, 3, 4]),  # Same prefix, fewer losses.
        ((1, 2), [0, 3, 4]),  # Same cost, longer prefix.
        ((1, 2, 3), [2, 3, 4]),  # A longer prefix cannot cost extra images.
        ((2, 4), [2, 3, 4]),  # One of the triggers is fresh.
    ],
)
def test_conditional_limit_preserves_fresh_images_and_never_costs_more(
    triggers: tuple[int, ...], kept: list[int]
) -> None:
    data = ["AAAA", "BBBB", "CCCC", "DDDD", "EEEE"]
    messages = [_resolved_image_result(i, value) for i, value in enumerate(data)]
    budget = RequestImageBudget()
    budget.record_delivered(messages[:-1])
    limit = ProviderImageLimitError(
        4,
        "Large images",
        request_only=True,
        trigger_digests=tuple(image_payload_digest("image/png", data[i]) for i in triggers),
    )
    assert _native_image_calls(budget.project(messages, request_limit=limit)) == [
        f"call-{i}" for i in kept
    ]


@pytest.mark.parametrize("role", ["user", "tool"])
def test_fresh_images_keep_the_first_blocks_and_every_path(role: str) -> None:
    delivered = [_resolved_image_result(i) for i in range(3)]
    budget = RequestImageBudget()
    route = "provider/vision::primary"
    budget.restore(None, None, model_reference=route)
    budget.record_delivered(delivered)
    fresh = _resolved_image_result(3)
    fresh[TOOL_RESULT_CONTENT_BLOCKS_FIELD] *= 3
    if role == "user":
        fresh = _as_user_message({**fresh, "id": "user-current"})

    # Delivered images give way before fresh ones.
    bounded = budget.project([*delivered, fresh], image_limit=4)
    assert _native_image_calls(bounded) == ([] if role == "user" else ["call-3"])
    assert bounded[-1] == fresh

    before = deepcopy(fresh)
    source = [*delivered, fresh]
    bounded = budget.project(source, image_limit=2, remember=True)
    field = "content" if role == "user" else TOOL_RESULT_CONTENT_BLOCKS_FIELD
    assert bounded[-1][field][:4] == fresh[field][:4]
    assert bounded[-1][field][4]["type"] == "text"
    assert bounded[-1][field][4] != bounded[0][TOOL_RESULT_CONTENT_BLOCKS_FIELD][0]
    assert bounded[-1][field][5] == fresh[field][5]
    assert fresh == before
    budget.record_delivered(bounded)
    pin = budget.take_unsaved_pin()
    delivery = budget.take_unsaved_delivery_pin()
    assert pin is not None and len(pin["deferred"]) == 1
    assert delivery is not None and pin["deferred"][0] not in delivery["images"]
    restored = RequestImageBudget()
    # Even a text-only fallback that upgrades an older pin must keep the
    # deferred image and the route that imposed its limit.
    older_pin = {key: value for key, value in pin.items() if key != "read_hints"}
    restored.restore(older_pin, delivery, model_reference="provider/text::other")
    text_only = [*bounded[:-1], {**fresh, field: fresh[field][1::2]}]
    restored.record_delivered(restored.project(text_only, remember=True))
    upgraded = restored.take_unsaved_pin()
    assert upgraded == pin
    restored.restore(upgraded, delivery, model_reference=route)
    assert restored.project(source, image_limit=2) == bounded
    assert restored.new_epoch(delivery).project(source) == source

    # A fallback to a different Connection reconsiders the never-sent block.
    # Only Compaction can also restore the already-retired images above.
    restored.restore(pin, delivery, model_reference="provider/vision::other")
    assert restored.project(source, remember=True) == [*bounded[:-1], fresh]
    replaced = restored.take_unsaved_pin()
    assert replaced is not None and not replaced["deferred"]
    assert replaced["payloads"] == pin["payloads"]


def test_projection_commits_nothing_until_asked() -> None:
    budget = RequestImageBudget()
    original = [_resolved_image_result(i) for i in range(4)]
    # Projecting a request does not acknowledge delivery: a failed request stays fresh.
    assert budget.project(original, image_limit=4, remember=True) == original
    unseen = budget.project([*original, _resolved_image_result(4)], image_limit=4)
    assert _native_image_calls(unseen) == _native_image_calls(original)
    # A projection without remember (e.g. for Compaction) does not commit retirement.
    budget.record_delivered(original)
    projected = budget.project([*original, _resolved_image_result(4)], image_limit=4)
    assert _native_image_calls(projected) == ["call-2", "call-3", "call-4"]
    assert budget.project(original) == original
    assert budget.take_unsaved_pin() is None


@pytest.mark.parametrize(
    ("max_bytes", "kept"),
    [(40, ["call-6", "call-7", "call-8"]), (None, [f"call-{i}" for i in range(2, 9)])],
    ids=["known-limit", "unknown-limit"],
)
def test_body_rejection_uses_known_excess_or_small_batches(
    max_bytes: int | None, kept: list[str]
) -> None:
    budget = RequestImageBudget()
    route = "provider/vision::primary"
    budget.restore(None, None, model_reference=route)
    messages = [_resolved_image_result(i, "A" * 10) for i in range(9)]
    budget.record_delivered(messages[:-1])

    smaller = budget.shrink(messages, max_bytes=max_bytes)

    assert _native_image_calls(smaller) == kept
    # All delivered images give way before the last, unseen image.
    while _native_image_calls(smaller) != ["call-8"]:
        fewer = budget.shrink(smaller, max_bytes=max_bytes)
        assert len(_native_image_calls(fewer)) < len(_native_image_calls(smaller))
        smaller = fewer
    text_only = budget.shrink(smaller, max_bytes=max_bytes)
    assert _native_image_calls(text_only) == []
    assert budget.shrink(text_only, max_bytes=max_bytes) == text_only
    pin = budget.take_unsaved_pin()
    assert pin is not None and len(pin["too_large"]) == 1
    restored = RequestImageBudget()
    delivery = budget.take_unsaved_delivery_pin()
    restored.restore(pin, delivery, model_reference="provider/text::other")
    restored.record_delivered(restored.project(text_only, remember=True))
    assert restored.take_unsaved_pin() is None
    restored.restore(pin, delivery, model_reference=route)
    assert restored.project(messages) == text_only


def test_oversized_replacement_omits_only_the_affected_image() -> None:
    budget = RequestImageBudget()
    messages = [_resolved_image_result(i, data) for i, data in enumerate(("AAAA", "BBBB", "CCCC"))]
    budget.record_delivered(messages[:1])
    smaller = budget.shrink(
        messages, max_bytes=None, image_digest=image_payload_digest("image/png", "BBBB")
    )
    assert _native_image_calls(smaller) == ["call-0", "call-2"]
    assert budget.project(messages) == smaller


def test_screenshot_reference_requires_identical_visible_pixels_and_target() -> None:
    def frame(index: int, data: str = "AAAA", target: str = "a") -> dict:
        shot = f"shot_{index}"
        encoded = PixelExactImageData(data, screenshot_id=shot, screenshot_target=target * 64)
        return {
            **_resolved_image_result(index, encoded),
            "name": "computer",
            "content": f'current screenshot_id="{shot}"',
        }

    budget = RequestImageBudget()
    source = [frame(0), frame(1), frame(2, "AAAB"), frame(3, "AAAB", "b")]
    visible = budget.project(source)
    assert _native_image_calls(visible) == ["call-0", "call-2", "call-3"]
    assert visible[1]["content"] == source[1]["content"]
    assert "shot_0" in visible[1][TOOL_RESULT_CONTENT_BLOCKS_FIELD][0]["text"]
    restored_frame = budget.project(visible[1:])
    assert restored_frame == source[1:]
    assert (
        restored_frame[0][TOOL_RESULT_CONTENT_BLOCKS_FIELD][0]["base64"].screenshot_id == "shot_1"
    )
    assert budget.project(deepcopy(visible)) == visible

    budget.record_delivered(visible)
    smaller = budget.project(visible, image_limit=2, remember=True)
    assert _native_image_calls(smaller) == ["call-2", "call-3"]
    assert "shot_0" not in smaller[1][TOOL_RESULT_CONTENT_BLOCKS_FIELD][0]["text"]
    restored = RequestImageBudget()
    restored.restore(budget.take_unsaved_pin(), budget.take_unsaved_delivery_pin())
    assert restored.project(source) == smaller
    assert _native_image_calls(restored.project([*source, frame(4)]))[-1] == "call-4"

    # Quick Chat publishes the id alongside the image in the User message.
    # A history transformation that hides the id must also prevent reuse.
    quick_chat: dict = {
        "id": "message",
        "role": "user",
        "content": [
            source[0][TOOL_RESULT_CONTENT_BLOCKS_FIELD][0],
            {"type": "text", "text": source[0]["content"]},
        ],
    }
    pair = [quick_chat, frame(1)]
    visible = RequestImageBudget().project(pair)
    assert "shot_0" in visible[1][TOOL_RESULT_CONTENT_BLOCKS_FIELD][0]["text"]
    # A Tool reference does not turn the Quick Chat source into a Tool image.
    pressure = RequestImageBudget()
    pressure.record_delivered([*visible, source[2]])
    limited = pressure.project([*pair, source[2]], image_limit=1)
    assert limited[:2] == visible
    assert _native_image_calls(limited) == []
    # Context hooks may remove every media block, including repeated user images.
    copies = [quick_chat, {**quick_chat, "id": "copy"}]
    projected = RequestImageBudget().project(copies)
    assert "shot_0" in projected[1]["content"][0]["text"]
    expanded = expand_repeated_images(projected)
    assert expanded == copies
    for msg in expanded:
        msg["content"] = [part for part in msg["content"] if part["type"] != "media"]
    assert RequestImageBudget().project(expanded) == expanded
    quick_chat["content"].pop()
    assert RequestImageBudget().project(pair) == pair


def test_repeated_read_requires_same_original_and_preserves_simultaneous_comparisons() -> None:
    def read(index: int, digest: bytes = b"a", path: str = "a.png") -> list[dict]:
        call = {"id": f"call-{index}", "name": "read", "arguments": {"path": path}}
        return [
            {"role": "assistant", "tool_calls": [call]},
            _resolved_image_result(index, OriginalImageData("AAAA", digest)),
        ]

    comparison = read(3)
    comparison[0]["tool_calls"].extend(read(4)[0]["tool_calls"])
    comparison.append(read(4)[1])
    proxied = read(5)
    call = proxied[0]["tool_calls"][0]
    proxied[0]["tool_calls"] = [{"id": call["id"], "name": "call_tool", "arguments": call}]
    source = [*read(0, b"other"), *read(1), *read(2, path="b.png"), *comparison, *proxied]
    assert _native_image_calls(limit_request_images(source)) == [f"call-{i}" for i in range(5)]

    # The latest read refers to one half of the older comparison. Neither
    # half can retire while that reference is recent, even under full pressure.
    budget = RequestImageBudget()
    history = [*source, *read(6, b"new")]
    projected = budget.project(history)
    budget.record_delivered(projected)
    reduced = budget.reduce_upload(projected, size_bytes=500, target_bytes=100)
    assert reduced is not None and _native_image_calls(reduced) == ["call-3", "call-4", "call-6"]
    # The comparison and its reference can now leave together.
    older = [*reduced, *read(7, b"more")]
    limited = budget.reduce_upload(older, size_bytes=500, target_bytes=100)
    assert limited is not None and _native_image_calls(limited) == ["call-6", "call-7"]
    pin = budget.take_unsaved_pin()
    assert pin is not None
    assert {key[1] for key in pin["payloads"]} == {f"call-{i}" for i in range(6)}

    # The first member becomes a lone repeat when its comparison partner is
    # rejected. The retried request and a reloaded Session must already agree.
    comparison[-1][TOOL_RESULT_CONTENT_BLOCKS_FIELD][0]["base64"] = "BBBB"
    subset = [*read(1), *comparison]
    budget = RequestImageBudget()
    retry = budget.shrink(
        subset, max_bytes=None, image_digest=image_payload_digest("image/png", "BBBB")
    )
    budget.record_delivered(retry)
    restored = RequestImageBudget()
    restored.restore(budget.take_unsaved_pin(), budget.take_unsaved_delivery_pin())
    assert restored.project(subset) == retry


def test_hard_pressure_retires_screens_before_files_and_never_reserves_a_huge_image() -> None:
    user = _as_user_message({**_resolved_image_result(0), "id": "user"})
    file = _resolved_image_result(1, "A" * 800)
    screen = {**_resolved_image_result(2, "B" * 100), "name": "computer"}
    budget = RequestImageBudget()
    budget.record_delivered([user, file, screen])
    source = [user, file, screen, _resolved_image_result(3, "C" * 100)]
    for smaller in (
        budget.project(source, image_limit=3),
        budget.shrink(source, max_bytes=1100, size_bytes=1150),
    ):
        assert _native_image_calls(smaller) == ["call-1", "call-3"]
        assert smaller[0] == user


@pytest.mark.parametrize(
    ("excess", "kept"),
    [
        (128, [1, 2, 3, 4, 6, 7, 8]),  # Duplicate alone suffices.
        (384, [1, 2, 3, 6, 7, 8]),  # Then the screenshot.
        (385, [3, 6, 7, 8]),  # Make room with the entire older comparison.
        (4096, [6, 7, 8]),  # Even an unreachable target protects recent and unseen images.
    ],
)
def test_upload_reduction_uses_transmitted_sizes_and_preserves_tool_batches(
    excess: int, kept: list[int]
) -> None:
    user = _as_user_message({**_resolved_image_result(0), "id": "user"})
    duplicate = OriginalImageData("A" * 1024, b"same")
    source = [
        user,
        {"role": "assistant", "tool_calls": [{"id": "call-1"}, {"id": "call-2"}]},
        _resolved_image_result(1),
        _resolved_image_result(2),
        _resolved_image_result(3),
        {**_resolved_image_result(4, "B" * 1024), "name": "computer"},
        _resolved_image_result(5, duplicate),
        _resolved_image_result(6),
        _resolved_image_result(7, duplicate),
        _resolved_image_result(8),
    ]
    budget = RequestImageBudget()
    budget.record_delivered(source)
    source[-3] = _resolved_image_result(6, "CCCC")  # Same address but fresh pixels.
    sizes = (4, 4, 4, 4, 256, 128, 4, 128, 4)
    reduced = budget.reduce_upload(
        source, size_bytes=5000, target_bytes=5000 - excess, image_sizes=sizes
    )
    assert reduced is not None
    assert reduced[0] == user
    assert _native_image_calls(reduced) == [f"call-{index}" for index in kept]
    assert _native_image_calls(source) == [f"call-{index}" for index in range(1, 9)]

    budget.record_delivered(reduced)
    delivery = budget.take_unsaved_delivery_pin()
    restored = RequestImageBudget()
    restored.restore(budget.take_unsaved_pin(), delivery)
    assert restored.project(source) == reduced
    assert restored.new_epoch(delivery).project(source) == source


def test_upload_reduction_cannot_retire_an_address_shared_with_recent_work() -> None:
    # A public message id can recur in imported or forked history.
    old = {**_resolved_image_result(1), "id": "reused"}
    recent = {**_resolved_image_result(3), "id": "reused"}
    source = [old, _resolved_image_result(2), recent]
    budget = RequestImageBudget()
    budget.record_delivered(source)
    assert budget.reduce_upload(source, size_bytes=500, target_bytes=100) is None
    assert budget.take_unsaved_pin() is None


def test_measured_overflow_keeps_a_fresh_prefix_and_only_suggests_available_reads() -> None:
    source = [_resolved_image_result(i, "A" * 1024) for i in range(5)]
    for i, msg in enumerate(source):
        msg[TOOL_RESULT_CONTENT_BLOCKS_FIELD][1]["text"] = f"[Image: {i} - Path: /{i}.png]"
    source[-1][TOOL_RESULT_CONTENT_BLOCKS_FIELD].pop()  # hook without an accessible file
    source[-1].pop("tool_call_id")
    for can_read in (True, False):
        budget = RequestImageBudget(can_read_files=can_read)
        limited = budget.shrink(source, size_bytes=6400, max_bytes=4600)
        assert limited[:3] == source[:3]
        notes = [msg[TOOL_RESULT_CONTENT_BLOCKS_FIELD][0]["text"] for msg in limited[-2:]]
        assert ("read" in notes[0]) is can_read
        assert "read" not in notes[1]
        pin = budget.take_unsaved_pin()
        assert pin is not None and len(pin["deferred"]) == 1
        # A later grant or withdrawal changes new notices, never the existing prefix.
        restored = RequestImageBudget(can_read_files=not can_read)
        restored.restore(pin, None)
        assert restored.project(source)[:-1] == limited[:-1]
        assert restored.project(source)[-1] == source[-1]
        more = restored.project(source, image_limit=1, remember=True)
        assert ("read" in more[1][TOOL_RESULT_CONTENT_BLOCKS_FIELD][0]["text"]) is not can_read
        assert more[3] == limited[3]

        # A pin without a recorded route can still follow a Model switch.
        history = [ChatMessage.assistant(content="Done", model="provider/small")]
        restored.restore(pin, None, history=history, model_reference="provider/small::api-key")
        assert restored.project(source)[:-1] == limited[:-1]
        restored.restore(pin, None, history=history, model_reference="provider/large::api-key")
        assert restored.project(source) == source

        # A text-only hop must not become the source of the legacy image limit.
        restored.restore(
            pin,
            None,
            history=history,
            model_reference="provider/text::api-key",
            temporary_route=True,
        )
        restored.project([{"role": "user", "content": "again"}], remember=True)
        upgraded = restored.take_unsaved_pin()
        assert upgraded is not None
        history.append(ChatMessage.assistant(content="Done", model="provider/text"))
        restored.restore(upgraded, None, history=history, model_reference="provider/small::api-key")
        assert restored.project(source)[:-1] == limited[:-1]


def test_retirements_and_acknowledged_images_persist() -> None:
    history = [_resolved_image_result(i) for i in range(6)]
    current = _as_user_message({**_resolved_image_result(6), "id": "user-current"})
    messages = [*history, current]
    first_run = RequestImageBudget()
    first_run.record_delivered(history)
    delivery_pin = first_run.take_unsaved_delivery_pin()
    retired = first_run.shrink(messages, max_bytes=None)
    pin = first_run.take_unsaved_pin()
    assert pin is not None
    assert first_run.take_unsaved_pin() is None

    next_run = RequestImageBudget()
    next_run.restore(pin, delivery_pin)

    # The next Run renders the same notes, so its request prefix stays cached.
    assert next_run.project(messages) == retired
    # Only acknowledged images may retire; the new user turn's image is fresh.
    without_evidence = RequestImageBudget().project(messages, image_limit=1)
    assert _native_image_calls(without_evidence) == ["call-0"]
    fresh_only = next_run.project(messages, image_limit=1)
    assert _native_image_calls(fresh_only) == []
    assert fresh_only[-1] == current


@pytest.mark.parametrize("retirement", ["none", "current", "restored", "legacy"])
def test_changed_image_at_the_same_address_is_fresh(retirement: str) -> None:
    original = _resolved_image_result(0)
    budget = RequestImageBudget()
    budget.record_delivered([original])
    if retirement != "none":
        delivered = budget.take_unsaved_delivery_pin()
        budget.shrink([original], max_bytes=None)
        pin = budget.take_unsaved_pin()
        assert pin is not None
        if retirement != "current":
            budget = RequestImageBudget()
            budget.restore({"images": pin["images"]} if retirement == "legacy" else pin, delivered)
        assert _native_image_calls(budget.project([original])) == []
    changed = deepcopy(original)
    changed[TOOL_RESULT_CONTENT_BLOCKS_FIELD][0]["base64"] = "BBBB"

    assert budget.project([changed]) == [changed]
    projected = budget.project([changed, _resolved_image_result(1)], image_limit=1)
    assert _native_image_calls(projected) == ["call-0"]


def test_unacknowledged_images_stay_fresh_after_restore() -> None:
    old = _as_user_message({**_resolved_image_result(0), "id": "failed-user"})
    new = _as_user_message({**_resolved_image_result(1), "id": "new-user"})
    budget = RequestImageBudget()
    budget.restore(None, None)

    assert budget.project([old, new], image_limit=1)[0] == old

    budget.record_delivered([old])
    evidence = budget.take_unsaved_delivery_pin()
    restored = RequestImageBudget()
    restored.restore(None, evidence)
    assert restored.project([old, new], image_limit=1)[0]["content"][0]["type"] == "text"
    changed = deepcopy(old)
    changed["content"][0]["base64"] = "BBBB"
    assert restored.project([changed, new], image_limit=1)[0] == changed
    # A fallback can receive a different encoding of the same upload. Returning
    # to either route must leave room for the fresh upload, even after Compaction.
    backup = RequestImageBudget()
    backup.restore(None, evidence, temporary_route=True, model_reference="p/backup")
    backup.record_delivered([changed])
    retained = retain_delivery_pin(backup.take_unsaved_delivery_pin(), [old])
    reopened = RequestImageBudget()
    reopened.restore(None, retained)
    for seen in (old, changed):
        assert reopened.project([seen, new], image_limit=1)[-1] == new
    assert retain_delivery_pin(retained, [new]) is None

    # A change on the same route supersedes its earlier payload.
    restored.record_delivered([changed])
    updated = restored.take_unsaved_delivery_pin()
    assert updated is not None and len(updated["images"]) == 1
    newest = RequestImageBudget()
    newest.restore(None, updated)
    assert newest.project([old, new], image_limit=1)[0] == old

"""Provider limits retire delivered images before deferring unseen images."""

from __future__ import annotations

from copy import deepcopy

import pytest

from core.attachments.images import image_payload_digest
from core.chat.wire_shaping import RequestImageBudget, limit_request_images
from core.providers.adapter import TOOL_RESULT_CONTENT_BLOCKS_FIELD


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


def test_count_limit_retires_the_oldest_down_to_half_then_preserves_the_prefix() -> None:
    budget = RequestImageBudget()
    original = [_resolved_image_result(i) for i in range(10)]
    original[0] = _as_user_message({**original[0], "id": "reference"})
    budget.record_delivered(original)
    expanded = [*original, _resolved_image_result(10)]

    bounded = budget.project(expanded, image_limit=10, remember=True)

    # One image over the limit retires down to five, across user and Tool roles.
    assert _native_image_calls(bounded) == [f"call-{i}" for i in range(6, 11)]
    assert all(block["type"] != "media" for block in bounded[0]["content"])
    assert _native_image_calls(original) == [f"call-{i}" for i in range(1, 10)]
    budget.record_delivered(bounded)
    continued = budget.project([*bounded, _resolved_image_result(11)], image_limit=10)
    assert continued[: len(bounded)] == bounded
    # Attachment resolution restores retired pixels in every rebuild; the budget
    # keeps their notes even without pressure or a limit.
    assert budget.project(expanded) == bounded


@pytest.mark.parametrize("role", ["user", "tool"])
def test_fresh_images_keep_the_first_blocks_and_every_path(role: str) -> None:
    delivered = [_resolved_image_result(i) for i in range(3)]
    budget = RequestImageBudget()
    budget.record_delivered(delivered)
    fresh = _resolved_image_result(3)
    fresh[TOOL_RESULT_CONTENT_BLOCKS_FIELD] *= 3
    if role == "user":
        fresh = _as_user_message({**fresh, "id": "user-current"})

    # Delivered images give way, however far below half the limit that leaves.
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
    restored.restore(pin, delivery)
    assert restored.project(source) == bounded
    assert restored.new_epoch(delivery).project(source) == source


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
    assert _native_image_calls(projected) == ["call-3", "call-4"]
    assert budget.project(original) == original
    assert budget.take_unsaved_pin() is None


@pytest.mark.parametrize(
    ("max_bytes", "kept"),
    [(40, ["call-7", "call-8"]), (None, ["call-5", "call-6", "call-7", "call-8"])],
    ids=["known-limit", "unknown-limit"],
)
def test_body_rejection_retires_image_data_down_to_half(
    max_bytes: int | None, kept: list[str]
) -> None:
    budget = RequestImageBudget()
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
    restored.restore(pin, budget.take_unsaved_delivery_pin())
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
        restored = RequestImageBudget(can_read_files=can_read)
        restored.restore(pin, None)
        assert restored.project(source)[:-1] == limited[:-1]
        assert restored.project(source)[-1] == source[-1]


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
    restored.record_delivered([changed])
    updated = restored.take_unsaved_delivery_pin()
    assert updated is not None and len(updated["images"]) == 1
    newest = RequestImageBudget()
    newest.restore(None, updated)
    assert newest.project([old, new], image_limit=1)[0] == old

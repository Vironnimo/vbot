"""The resume UUID must select exactly the SDK input or the confirmed Assistant block."""

from __future__ import annotations

import json
from functools import partial
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from core.providers._claude_agent_checkpoint import checkpoint, input_checkpoint

SESSION = str(UUID(int=101))
STEER = str(UUID(int=102))
REQUEST = {"sessionId": SESSION, "type": "api-request", "querySource": "sdk"}


def _id(number: int) -> str:
    return str(UUID(int=number))


def _entry(index: int, kind: str, *blocks: dict[str, Any]) -> dict[str, Any]:
    row = {
        "uuid": _id(index),
        "parentUuid": _id(index - 1) if index else None,
        "sessionId": SESSION,
        "isSidechain": False,
        "type": kind,
    }
    if kind == "attachment":
        return {**row, "attachment": blocks[0]}
    return {**row, "message": {"role": kind, "content": list(blocks)}}


def _write(path: Path, rows: list[dict[str, Any]]) -> None:
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8", newline="\n")


def test_retry_selects_the_request_after_results_and_steering(tmp_path: Path) -> None:
    path = tmp_path / "transcript.jsonl"
    rows = [
        _entry(0, "user", {"type": "text", "text": "start"}),
        _entry(1, "attachment", {"type": "environment"}),
        REQUEST,
        _entry(2, "assistant", {"type": "tool_use", "id": "a"}),
        _entry(3, "assistant", {"type": "tool_use", "id": "b"}),
        {
            **_entry(4, "user", {"type": "tool_result", "tool_use_id": "a"}),
            "parentUuid": _id(2),
            "sourceToolAssistantUUID": _id(2),
        },
        {
            **_entry(5, "user", {"type": "tool_result", "tool_use_id": "b"}),
            "parentUuid": _id(3),
            "sourceToolAssistantUUID": _id(3),
        },
        _entry(6, "attachment", {"type": "prompt_snapshot"}),
    ]
    _write(path, [*rows, REQUEST])
    results = ("b", "a")
    retry = partial(checkpoint, path, session_id=SESSION, assistant_uuid=_id(3))
    assert retry(result_ids=results) == _id(6)
    assert retry(result_ids=results, prompt_uuid=STEER) is None
    before = partial(input_checkpoint, path, session_id=SESSION, prompt_uuid=None)
    assert before(assistant_uuid=_id(3), result_ids=()) == _id(1)
    assert checkpoint(path, session_id=SESSION, result_ids=results) is None
    # The next handoff reused the ids but stopped before its API request.
    _write(
        path,
        [
            *rows,
            REQUEST,
            _entry(7, "assistant", {"type": "tool_use", "id": "a"}),
            _entry(8, "assistant", {"type": "tool_use", "id": "b"}),
        ],
    )
    assert checkpoint(path, session_id=SESSION, assistant_uuid=_id(8), result_ids=results) is None
    assert before(assistant_uuid=_id(8), result_ids=results) == _id(6)
    assert before(assistant_uuid=_id(8), result_ids=("a",)) is None
    rows.extend(
        [
            _entry(7, "attachment", {"type": "queued_command", "source_uuid": STEER}),
            REQUEST,
            _entry(8, "assistant", {"type": "text", "text": "partial"}),
            _entry(9, "user", {"type": "text", "text": "synthetic interruption"}),
        ]
    )
    _write(path, rows)
    assert retry(result_ids=results, prompt_uuid=STEER) == _id(7)
    assert before(assistant_uuid=_id(8), result_ids=results, prompt_uuid=STEER) == _id(7)
    assert before(assistant_uuid=_id(8), result_ids=results) is None
    assert retry(result_ids=("a",), prompt_uuid=STEER) is None
    assert retry(result_ids=results) is None
    assert checkpoint(path, session_id=SESSION, prompt_uuid=_id(0)) is None
    # A valid Result id must still point to its own Assistant block.
    rows[5]["parentUuid"] = rows[5]["sourceToolAssistantUUID"] = _id(3)
    _write(path, rows)
    assert retry(result_ids=results, prompt_uuid=STEER) is None


def test_parked_tool_resumes_before_synthetic_results_or_a_direct_handoff(tmp_path: Path) -> None:
    path = tmp_path / "transcript.jsonl"
    rows = [
        _entry(0, "user", {"type": "text", "text": "start"}),
        _entry(1, "assistant", {"type": "thinking", "signature": "signed"}),
        _entry(2, "assistant", {"type": "tool_use", "id": "a"}),
    ]
    # Stopping a parked process appends a synthetic failed Result after the Call.
    _write(
        path,
        [*rows, _entry(3, "user", {"type": "tool_result", "tool_use_id": "a", "is_error": True})],
    )
    assert checkpoint(path, session_id=SESSION, assistant_uuid=_id(2)) == _id(2)
    assert checkpoint(path, session_id=SESSION, assistant_uuid=_id(2), result_ids=("a",)) is None
    rows.extend(
        [
            _entry(
                3,
                "user",
                {"type": "tool_result", "tool_use_id": "a"},
                {"type": "text", "text": "steer"},
            ),
            _entry(4, "attachment", {"type": "prompt_snapshot"}),
            REQUEST,
        ]
    )
    _write(path, rows)
    assert checkpoint(path, session_id=SESSION, assistant_uuid=_id(2)) == _id(2)
    assert checkpoint(path, session_id=SESSION, assistant_uuid=_id(2), result_ids=("a",)) is None
    assert checkpoint(path, session_id=SESSION, assistant_uuid=_id(3)) is None


@pytest.mark.parametrize("corruption", ["broken-chain", "duplicate", "wrong-session", "truncated"])
def test_uncertain_native_history_falls_back_to_canonical_restore(
    tmp_path: Path, corruption: str
) -> None:
    path = tmp_path / "transcript.jsonl"
    prompt = _entry(0, "user", {"type": "text", "text": "start"})
    answer = _entry(1, "assistant", {"type": "text", "text": "done"})
    if corruption == "broken-chain":
        answer["parentUuid"] = None
    if corruption == "duplicate":
        prompt["uuid"] = answer["parentUuid"] = answer["uuid"]
    if corruption == "wrong-session":
        prompt["sessionId"] = _id(123)
    _write(path, [prompt, REQUEST, answer])
    if corruption == "truncated":
        with path.open("ab") as stream:
            stream.write(b'{"type":')
    assert checkpoint(path, session_id=SESSION, assistant_uuid=_id(1)) is None
    assert (
        input_checkpoint(
            path, session_id=SESSION, assistant_uuid=_id(1), prompt_uuid=None, result_ids=()
        )
        is None
    )

"""Compaction run coordination boundary: Chat is reached only through its public host contract."""

import ast
from pathlib import Path
from typing import Any

import pytest

from core.chat import ChatMessage
from core.compaction import CompactionService
from core.compaction.run_coordination import CompactionRunCoordinator
from tests.core.chat.chat_loop_compaction_test_support import (
    RecordingCompactionAdapter,
    auto_compact,
    real_compaction_runtime,
)
from tests.core.chat.chat_loop_support import StubModels, build_chat_loop


def test_coordinator_imports_no_private_chat_contracts() -> None:
    source_path = Path(CompactionRunCoordinator.__module__.replace(".", "/") + ".py")
    tree = ast.parse(source_path.read_text(encoding="utf-8"))

    private_chat_imports = [
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        and node.module is not None
        and node.module.startswith("core.chat")
        for alias in node.names
        if alias.name.startswith("_")
    ]

    assert private_chat_imports == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("trigger", "input_limit", "expected"),
    [
        ({"type": "input_tokens", "tokens": 100_000}, None, True),
        ({"type": "context_ratio", "threshold": 0.8, "tokens": 100_000}, None, True),
        ({"type": "context_ratio", "threshold": 0.8}, 250_000, True),
        ({"type": "context_ratio", "threshold": 0.8}, None, False),
    ],
    ids=["absolute", "capped-ratio", "input-limit", "ratio-without-capacity"],
)
async def test_automatic_limits_without_a_catalog_or_reported_window(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    trigger: dict[str, Any],
    input_limit: int | None,
    expected: bool,
) -> None:
    adapter = RecordingCompactionAdapter([], summaries=["Previous work."])
    monkeypatch.setattr(adapter, "input_token_limit", lambda _model: input_limit)
    runtime = real_compaction_runtime(
        tmp_path,
        adapter,
        {
            "enabled": True,
            "trigger": trigger,
            "strategy": {"type": "summary_tail", "tail_tokens": 1},
        },
        models=StubModels({}),
    )
    session = runtime.chat_sessions.create("coder", session_id="session-one")
    session.append(ChatMessage.user("Previous work " * 5000))
    session.append(ChatMessage.assistant(model="openai/gpt-5.2", content="Done."))
    session.append(ChatMessage.user("Continue."))
    loop = build_chat_loop(runtime, compaction_service=CompactionService())

    await auto_compact(loop, runtime.agents.get("coder"), session, usage={"input_tokens": 200_000})

    assert (session.load()[-1].role == "compaction_checkpoint") is expected

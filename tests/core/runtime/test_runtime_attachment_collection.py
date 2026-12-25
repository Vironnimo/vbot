"""Runtime collects attachments only when admission and producers are quiescent."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

import core.attachments._collection as collection
from core.attachments import AttachmentStore
from core.chat import ChatMessage
from core.runtime import Runtime
from core.sessions import ChatSessionManager
from core.utils.config import Config


@pytest.mark.asyncio
@pytest.mark.usefixtures("current_format_data_directory")
@pytest.mark.parametrize("closing", ["clean", "failed", "synchronous"])
async def test_shutdown_only_collects_after_a_successful_async_drain(
    tmp_path: Path, closing: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = Runtime(Config(data_dir=tmp_path))
    sessions = ChatSessionManager(tmp_path, maintain_search=False)
    attachments = AttachmentStore(tmp_path)
    orphan = attachments.store("orphan.txt", b"orphan")
    session = sessions.create("coder")
    session.append(ChatMessage.user(f"Path: {orphan.file_path}"))
    sessions.delete(session.address)
    upload = attachments.store("unused.txt", b"unused")
    now = datetime(2026, 10, 25, tzinfo=UTC)
    monkeypatch.setattr(collection, "utc_now_timestamp", lambda: now.isoformat())
    sidecar = Path(upload.file_path).with_suffix(".json")
    metadata = json.loads(sidecar.read_text(encoding="utf-8"))
    metadata["stored_at"] = (now - timedelta(days=10)).isoformat()
    sidecar.write_text(json.dumps(metadata), encoding="utf-8", newline="\n")

    runtime._chat_sessions = sessions  # noqa: SLF001 - lifecycle-owned resources.
    runtime._attachment_store = attachments  # noqa: SLF001
    if closing == "failed":

        async def fail() -> None:
            raise RuntimeError("producer failed to drain")

        runtime._speech = SimpleNamespace(close=lambda: None, aclose=fail)  # type: ignore[assignment]  # noqa: SLF001
        with pytest.raises(RuntimeError):
            await runtime.aclose()
    elif closing == "clean":
        await runtime.aclose()
    else:
        runtime.stop()
    assert Path(orphan.file_path).exists() is (closing != "clean")
    assert Path(upload.file_path).exists() is (closing != "clean")

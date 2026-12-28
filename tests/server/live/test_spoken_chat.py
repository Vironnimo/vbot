"""Spoken titles must resolve uniquely across the whole personal chat list."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.agents import LIVE_VOICE_AGENT_ID
from core.sessions import ChatSessionManager
from server.live._work_target import spoken_chat_matches, spoken_name


@pytest.mark.asyncio
async def test_spoken_titles_respect_visibility_and_ambiguity_beyond_the_first_page(
    tmp_path: Path, current_format_data_directory: None
) -> None:
    with closing(ChatSessionManager(tmp_path, maintain_search=False)) as sessions:
        runtime = SimpleNamespace(chat_sessions=sessions)
        project = sessions.create("coder", "same", "demo", metadata={"auto_title": "C# Straße"})
        for _ in range(100):
            sessions.create("coder", metadata={"title": "Other"})
        sessions.create(LIVE_VOICE_AGENT_ID, metadata={"title": "C# Straße"})
        sessions.create("coder", metadata={"ephemeral": True, "title": "C# Straße"})
        sessions.create(
            "coder", metadata={"title": "C# Straße", "platform": "chat", "platform_conv_id": "123"}
        )
        cpp = sessions.create("coder", metadata={"title": "C++ Straße", "auto_title": "C# Straße"})
        key = spoken_name("  c#   STRASSE  ")
        assert await spoken_chat_matches(runtime, key) == [
            ("coder@demo", "same", project.generation_id)
        ]
        assert await spoken_chat_matches(runtime, spoken_name("C++ straße")) == [
            ("coder", cpp.id, cpp.generation_id)
        ]
        chat = sessions.create("coder", "same", metadata={"title": "C# Strasse"})
        assert set(await spoken_chat_matches(runtime, key)) == {
            ("coder@demo", "same", project.generation_id),
            ("coder", "same", chat.generation_id),
        }
        assert len(await spoken_chat_matches(runtime, spoken_name("Other"))) == 2

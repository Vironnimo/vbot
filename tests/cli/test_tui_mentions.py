"""Terminal file references follow the text submitted to the server."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from cli.tui.mentions import extract_mentions, format_mention, resolve_mentions
from cli.tui.state import Conversation
from cli.tui.transport import ClientError, TerminalClient
from tests.cli.cli_test_support import make_instance


@pytest.mark.parametrize(
    "path",
    ["src/Übersicht.md", "notes/my file.md", 'notes/a"b.md', "notes/a@b.md", "notes/a\\b.txt"],
)
def test_mention_tokens_round_trip_listed_names(path: str) -> None:
    assert extract_mentions("Read " + format_mention(path)) == [path]


@pytest.mark.asyncio
async def test_submitted_tokens_resolve_index_ignored_files_and_quoted_paths() -> None:
    calls: list[dict[str, Any]] = []

    class Listings:
        async def rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            calls.append(params)
            if "directory" not in params:
                return {"files": ["new.py", "docs/Übersicht.md", 'notes/a"b.md']}
            return {"entries": [{"name": "ignored.txt", "kind": "file", "ignored": True}]}

    text = (
        'user@example.com @new.py. @docs\\Übersicht.md @"notes/a\\"b.md" '
        '@secret/ignored.txt @../outside.txt @"C:/outside.txt" @nobody'
    )
    assert await resolve_mentions(
        cast(Any, Listings()), {"agent_id": "main", "session_id": "s"}, text
    ) == ["new.py", "docs/Übersicht.md", 'notes/a"b.md', "secret/ignored.txt"]
    assert all(
        ".." not in call.get("directory", "") and ":" not in call.get("directory", "")
        for call in calls
    )
    view = Conversation("main", mentions=["old.py"])
    assert "file_mentions" not in view.submission(text)
    assert extract_mentions("No files remain") == []


@pytest.mark.asyncio
async def test_file_lookup_distinguishes_absent_folders_from_failed_reads(tmp_path: Path) -> None:
    async def respond(request: httpx.Request) -> httpx.Response:
        params = json.loads(request.content)["params"]
        if "directory" not in params:
            return httpx.Response(200, json={"ok": True, "result": {"files": ["notes.md"]}})
        reason = "not_found" if params["directory"] == "absent" else "timeout"
        error = {"code": "domain_error", "message": "listing failed", "data": {"reason": reason}}
        return httpx.Response(400, json={"ok": False, "error": error})

    params = {"agent_id": "main", "session_id": "s"}
    async with TerminalClient(
        make_instance(tmp_path), transport=httpx.MockTransport(respond)
    ) as client:
        assert await resolve_mentions(client, params, "@notes.md @absent/path") == ["notes.md"]
        with pytest.raises(ClientError) as failure:
            await resolve_mentions(client, params, "@notes.md @build/out.log")
        assert failure.value.data["reason"] == "timeout"

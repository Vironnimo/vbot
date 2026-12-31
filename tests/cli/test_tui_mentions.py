"""Terminal file references follow the text submitted to the server."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from cli.tui.completion import trigger_for
from cli.tui.mentions import extract_mentions, format_mention, resolve_mentions, retained_mentions
from cli.tui.state import Conversation
from cli.tui.transport import ClientError, TerminalClient
from tests.cli.cli_test_support import make_instance


@pytest.mark.parametrize(
    "path",
    [
        "src/Übersicht.md",
        "notes/my file.md",
        'notes/a"b.md',
        "notes/a@b.md",
        "notes/a\\b.txt",
        "a`b'c",
        "report\n@.env",
        "report\r\n@other",
        "report\u2028@other",
        r"report\u000a@other",
    ],
)
def test_mention_tokens_round_trip_listed_names(path: str) -> None:
    token = format_mention(path)
    assert token.splitlines() == [token]
    assert extract_mentions("Read " + token) == [path]
    assert retained_mentions(token, [path, ".env"]) == [path]


@pytest.mark.parametrize(
    "literal",
    [
        "`@no`",
        "``a ` @no ` b``",
        "`a\n@no`",
        '"see `one "` and @no"',
        "`@no",
        "    @no",
        "\t@no",
        " > @no",
        "- > @no",
        "- - > @no",
        "-     @no",
        "9. Task\n\n       @no",
        "10. Task\n\n        @no",
        "10. Task\n\n    > @no",
        "10. Task\n    > quoted\n   @no",
        "- Task\n\n    ```\n   @no\n  ```",
        "10. Task\n\n    ```\n    @no\n    ```",
        "10. Task\n\nDone\n\n    @no",
        "- - -\n\n    @no",
        "Text\n10. No list\n\n    @no",
        "- ```js\n  @no\n  ```",
        "10. ~~~\n    @no\n    ~~~",
        "```py\n@no\n```",
        "~~~~\n~~~\n@no\n~~~~",
        '"@no"',
        "'don't @no'",
        "‘don’t @no’",
        "„@no“",
        "‚@no‘",
        "“@no”",
        "«@no»",
        "»@no«",
        "‹@no›",
        "›@no‹",
        r'"@\"no file\""',
        """'see @"no file"'""",
        r"\@no",
    ],
)
def test_examples_never_open_the_picker_or_turn_into_snapshots(literal: str) -> None:
    text = literal + "\n@ok"
    prefix = literal[: literal.index("no") + 2]
    assert trigger_for(text, prefix.count("\n"), len(prefix.split("\n")[-1])) is None
    assert extract_mentions(text) == ["ok"]
    assert retained_mentions(text, ["no", "no file", "ok"]) == ["ok"]


@pytest.mark.parametrize(
    "text",
    [
        'I use a 15" display and @ok with "this"',
        'Use "@" in @ok',
        "See `open\n\n@ok\n\nend`",
        "10. Task\n    @ok",
        "10. Task\n\n       @ok",
        "100) Task\n\n     @ok",
        "- Task\n  - Subtask\n\n    @ok",
        '@"open @hidden\n@ok\nfinish"',
        '`@"unfinished` @ok',
        'Use `@"` with "quotes" and @ok',
        r"Use `C:\` and `@.env` now @ok",
        r"Use ``C:\`` and `@.env` now @ok",
        'Quoted "@.env and @" here @ok',
    ],
)
def test_examples_leave_independent_mentions_available(text: str) -> None:
    assert extract_mentions(text) == ["ok"]
    prefix = text[: text.index("@ok") + 3]
    trigger = trigger_for(text, prefix.count("\n"), len(prefix.split("\n")[-1]))
    assert trigger is not None and trigger.query == "ok"
    assert retained_mentions(text, ["ok"]) == ["ok"]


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
        '10. user@example.com @new.py. @docs\\Übersicht.md\n\n    @"notes/a\\"b.md" '
        '@secret/ignored.txt @../outside.txt @"C:/outside.txt" @nobody'
    )
    paths, root = await resolve_mentions(
        cast(Any, Listings()), {"agent_id": "main", "session_id": "s"}, text
    )
    assert paths == ["new.py", "docs/Übersicht.md", 'notes/a"b.md', "secret/ignored.txt"]
    assert root is None
    assert all(
        ".." not in call.get("directory", "") and ":" not in call.get("directory", "")
        for call in calls
    )
    view = Conversation("main", mentions=["old.py"])
    assert "file_mentions" not in view.submission(text)
    assert extract_mentions("No files remain") == []


@pytest.mark.asyncio
async def test_selected_file_must_still_exist_in_the_chosen_working_directory() -> None:
    class Listing:
        root = "/one"
        files = ["note.md."]

        async def rpc(self, method, params):
            return {"root": self.root, "files": self.files, "entries": []}

    client = cast(Any, Listing())
    selected = {"note.md": "/one"}
    # A trailing sentence period must not substitute a different existing file.
    with pytest.raises(ClientError, match="note.md"):
        await resolve_mentions(client, {}, "@note.md.", selected=selected)
    client.files.append("note.md")
    client.root = "/two"
    with pytest.raises(ClientError, match="working directory"):
        await resolve_mentions(client, {}, "@note.md.", selected=selected)
    client.root = "/one"
    assert await resolve_mentions(client, {}, "@note.md.", selected=selected) == (
        ["note.md"],
        "/one",
    )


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
        assert await resolve_mentions(client, params, "@notes.md @absent/path") == (
            ["notes.md"],
            None,
        )
        with pytest.raises(ClientError) as failure:
            await resolve_mentions(client, params, "@notes.md @build/out.log")
        assert failure.value.data["reason"] == "timeout"

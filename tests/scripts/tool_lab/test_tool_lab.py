"""Smoke tests of the Tool lab CLI (``python -m scripts.tool_lab``) commands that run offline."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from core.chat import ChatMessage
from core.chat.messages import ToolCall
from core.database import write_bootstrap_marker
from core.sessions._store_compression import decode_payload
from core.sessions.sessions import ChatSessionManager
from core.tools.file_state import FileReadState
from core.tools.model_names import model_tool_name
from scripts.tool_lab import definitions, replay, sessions
from scripts.tool_lab.__main__ import main
from scripts.tool_lab.sessions import Filters
from tests.core.sessions.history_fixtures import seed_history
from tests.core.tools.apply_patch_test_support import apply, context, registry


def test_probe_runs_a_case_file_through_the_production_tool_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    case_file = tmp_path / "cases.json"
    case_file.write_text(
        json.dumps(
            {
                "files": {"a.txt": "one\ntwo\n"},
                "cases": [
                    {
                        "name": "replace a read file",
                        "steps": [
                            {"tool": "read", "arguments": {"path": "a.txt"}},
                            {
                                "tool": "write",
                                "arguments": {"path": "a.txt", "content": "after\n"},
                            },
                        ],
                        "expect": {"ok": True, "files": {"a.txt": "after\n"}},
                    },
                    {
                        "name": "refuse replacement without a read",
                        "tool": "write",
                        "arguments": {"path": "a.txt", "content": "after"},
                        "expect": {
                            "ok": False,
                            "error_code": "file_not_read",
                            "files": {"a.txt": "one\ntwo\n"},
                        },
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    assert main(["probe", str(case_file)]) == 0
    assert "2/2 checked cases pass" in capsys.readouterr().out


def test_sessions_reads_a_copy_and_leaves_the_source_untouched(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    live = tmp_path / "live"
    live.mkdir()
    write_bootstrap_marker(live)
    manager = ChatSessionManager(live)
    session = manager.create("main", session_id="s1")
    seed_history(
        session,
        [
            ChatMessage.assistant(
                model="model",
                content=None,
                tool_calls=[
                    ToolCall(id="command", name="bash", arguments={"command": "exit 3"}),
                    ToolCall(id="edit", name="edit", arguments={}),
                ],
            ),
            ChatMessage.tool(
                tool_call_id="command",
                name="bash",
                content=json.dumps(
                    {
                        "ok": True,
                        "data": {"status": "exited", "exit_code": 3, "stdout": "a" * 12_000},
                    }
                ),
            ),
            ChatMessage.tool(
                tool_call_id="edit",
                name="edit",
                content=json.dumps({"ok": True, "data": {"content": "One edit applied."}}),
                tool_display={
                    "details": [
                        {"type": "notice", "level": "error", "text": "Second edit failed." * 1000}
                    ]
                },
            ),
            *_tool_call(
                3,
                "bash",
                {"command": "[int]'invalid'; 'done'"},
                {
                    "ok": True,
                    "data": {"status": "exited", "exit_code": 0, "powershell_error": True},
                },
            ),
        ],
    )
    manager.close()
    before = (live / "sessions.db").read_bytes()
    with closing(sqlite3.connect(live / "sessions.db")) as connection:
        [frame] = connection.execute(
            "SELECT content_zstd FROM entry_text WHERE content_zstd IS NOT NULL"
        ).fetchone()
        assert connection.execute(
            "SELECT count(*) FROM tool_call_payloads WHERE display_json_zstd IS NOT NULL"
        ).fetchone()[0]

    result_decodes = 0

    def count_result_decode(
        plain: str | None, compressed: bytes | None, *, placeholder: str | None = None
    ) -> str | None:
        nonlocal result_decodes
        if compressed == frame:
            result_decodes += 1
        return decode_payload(plain, compressed, placeholder=placeholder)

    monkeypatch.setattr(sessions, "decode_payload", count_result_decode)
    assert main(["sessions", str(live)]) == 0

    assert result_decodes == 1
    assert (live / "sessions.db").read_bytes() == before
    report = capsys.readouterr().out
    assert "3 Model calls and 0 nested calls" in report
    assert "3 ok, 0 failed" in report
    assert "nonzero exit: 1" in report
    assert "exit 0 with PowerShell error: 1" in report
    assert "Partial Tool results: 2" in report


def _tool_call(
    number: int, name: str, arguments: dict[str, Any], result: dict[str, Any]
) -> list[ChatMessage]:
    call = ToolCall(id=f"call-{number}", name=name, arguments=arguments)
    return [
        ChatMessage.assistant(model="model", content=None, tool_calls=[call]),
        ChatMessage.tool(tool_call_id=call.id, name=name, content=json.dumps(result)),
    ]


def _patch_call(number: int, patch: str, result: dict[str, Any]) -> list[ChatMessage]:
    return _tool_call(number, "apply_patch", {"patch": patch}, result)


def _patch(*lines: str) -> str:
    return "\n".join(("*** Begin Patch", *lines, "*** End Patch"))


def _update(old: str, new: str = "    value = 2") -> str:
    return _patch("*** Update File: src/app.py", "@@", f"-{old}", f"+{new}")


@pytest.mark.asyncio
async def test_replay_exports_session_edits_and_classifies_their_replay(tmp_path: Path) -> None:
    live = tmp_path / "live"
    live.mkdir()
    write_bootstrap_marker(live)
    manager = ChatSessionManager(live)
    add = _patch(
        "*** Add File: src/app.py",
        "+def main():",
        "+    value = 1",
        "+    return value",
        "+#" + "a" * 12_000,
    )
    created = {"content": "Created src/app.py (4 lines).", "evidence": "b" * 12_000}
    source = manager.create("main", session_id="s1")
    seed_history(
        source,
        [
            ChatMessage.user("change the value"),
            *_patch_call(1, add, {"ok": True, "data": created}),
            # Recorded as failed; the current engine tolerates the trailing blanks.
            *_patch_call(
                2,
                _update("    value = 1   "),
                {"ok": False, "error": {"code": "text_not_found", "message": "not found"}},
            ),
            *_patch_call(
                3,
                _update("    value = 1"),
                {"ok": True, "data": {"content": "Updated src/app.py (line 2)."}},
            ),
            ChatMessage.run_summary(
                run_id="run-1",
                status="completed",
                iteration_count=3,
                timing={
                    "started_at": "2026-09-30T10:00:00Z",
                    "completed_at": "2026-09-30T10:00:05Z",
                    "duration_ms": 5000,
                },
            ),
        ],
    )
    # A fork shares the settled prefix. Side Chat copies the fork's running
    # tail locally. Each later patch needs both the prefix and its own edits.
    fork = await manager.fork(source.address)
    updated = {"ok": True, "data": {"content": "Updated src/app.py (line 2)."}}
    seed_history(fork, _patch_call(4, _update("    value = 2", "    value = 3"), updated))
    await manager.fork(fork.address, side_chat_note="No patches of my own")
    side = await manager.fork(fork.address, side_chat_note="Continue the edit")
    seed_history(side, _patch_call(5, _update("    value = 3"), updated))
    manager.close()
    corpus = tmp_path / "work" / replay.CORPUS_NAME
    assert len(sessions.load_calls(live / "sessions.db")) == 5

    async with replay.replay_dispatcher() as dispatch:
        stats, session_count = await replay.export_corpus(
            live / "sessions.db", corpus, dispatch=dispatch, admit=Filters()
        )
        # A historical context-only hunk is invalid now, but must remain one
        # refused case rather than aborting every later replay in the corpus.
        refused = await dispatch(
            {"patch": _patch("*** Update File: src/app.py", "@@", " context only")},
            {"cwd/src/app.py": "context only\n"},
            {"cwd/src/app.py"},
        )
        assert not refused.ok and refused.error_code == "invalid_arguments"
        results = [
            result
            async for result in replay.replay_cases(
                replay.read_corpus(corpus), dispatch=dispatch, tool="apply_patch"
            )
        ]

    assert (session_count, stats.calls, stats.cases) == (3, 5, 5)
    assert [result.case["target"]["label"] for result in results] == [
        "self",
        "eventual",
        "self",
        "self",
        "self",
    ]
    assert [result.label for result in results] == ["same", "fixed", "same", "same", "same"]
    assert [result.case["session"] for result in results[-2:]] == [fork.id, side.id]
    assert "value = 3" in results[-1].case["files"][0]["content"]


@pytest.mark.asyncio
async def test_replay_confines_repaired_calls_and_corpus_files_to_each_case(tmp_path: Path) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("before", encoding="utf-8")
    # Corpus export could not decode this JSON text and retained no file snapshots.
    # Current production repair can decode it, including its explicit absolute path.
    encoded = json.dumps(
        [{"path": outside.as_posix(), "old_string": "before", "new_string": 'said "yes"'}]
    ).replace(r"\"yes\"", '"yes"')
    with pytest.raises(json.JSONDecodeError):
        json.loads(encoded)
    async with replay.replay_dispatcher() as dispatch:
        cases: list[tuple[str, Any, dict[str, str | None]]] = [
            ("edit", {"edits": encoded}, {}),
            ("read", {"path": str(outside)}, {}),
            ("write", {"file_path": str(outside), "content": "changed"}, {}),
            ("write", {"path": "../../escaped.txt", "content": "changed"}, {}),
            (
                "apply_patch",
                {"patch": _patch("*** Move File: source.txt -> " + outside.as_posix())},
                {"cwd/source.txt": "before"},
            ),
            (
                "apply_patch",
                {
                    "patch": _patch(
                        "*** Add File: safe.txt",
                        "+safe",
                        "*** Add File: " + outside.as_posix(),
                        "+changed",
                    )
                },
                {},
            ),
            ("read", {"path": "safe.txt"}, {str(outside): "changed"}),
            ("read", {"path": "safe.txt"}, {"../escaped.txt": None}),
            ("bash", {"command": "must never run"}, {}),
        ]
        for tool, arguments, files in cases:
            outcome = await dispatch(arguments, files, set(files), tool=tool)
            assert not outcome.ok and outcome.error_code == "replay_scope", outcome
            assert outcome.files == {}
            assert outside.read_text(encoding="utf-8") == "before"
        # Rewritten absolute and ordinary relative paths within a case still work.
        safe = await dispatch(
            {"path": "{replay-root}/cwd/safe.txt", "content": "after"},
            {"cwd/safe.txt": "before"},
            {"cwd/safe.txt"},
            tool="write",
        )
        assert safe.ok and safe.files == {"cwd/safe.txt": "after"}
        unread = await dispatch(
            {"path": "safe.txt", "content": "after"},
            {"cwd/safe.txt": "before"},
            set(),
            tool="write",
        )
        assert not unread.ok and unread.error_code == "file_not_read"
        assert unread.files == {"cwd/safe.txt": "before"}
        per_item = await dispatch(
            {"edits": [{"path": "safe.txt", "old_string": "before", "new_string": "after"}]},
            {"cwd/safe.txt": "before"},
            {"cwd/safe.txt"},
            tool="edit",
        )
        assert per_item.ok and per_item.files == {"cwd/safe.txt": "after"}


@pytest.mark.asyncio
async def test_replay_keeps_guarded_file_contents_and_reconstructs_only_recorded_reads(
    tmp_path: Path,
) -> None:
    live = tmp_path / "live"
    live.mkdir()
    write_bootstrap_marker(live)
    manager = ChatSessionManager(live)
    calls = []
    variants = ("old", "previous", "current", "anonymous", "partial", "unshown", "write")
    for index, variant in enumerate(variants):
        path = f"{variant}.txt"
        (tmp_path / path).write_text("before\n" if variant != "unshown" else "before\n" * 401)
        patch = _patch(f"*** Add File: {path}", "+new")
        if variant == "partial":
            patch = _patch(f"*** Add File: {path}", "+new", "*** Add File: extra.txt", "+extra")
        ctx = replace(
            context(tmp_path),
            session_generation_id=None if variant in {"anonymous", "partial", "write"} else "s1",
        )
        if variant == "write":
            args = {"path": path, "content": "new"}
            write_result = await registry().dispatch(replace(ctx, tool_name="write"), args)
            calls.extend(_tool_call(2 * index, "write", args, write_result))
        else:
            guard = apply(tmp_path, patch, ctx=ctx)
            if variant in {"old", "previous"}:
                historical = (
                    "this Session has not read it"
                    if variant == "old"
                    else "was not read with read in this conversation"
                )
                guard["error"]["message"] = (
                    f"No file was changed.\n{path} already exists and {historical}, so it was not "
                    "replaced. Its current content follows and now counts as read: send the same "
                    "call again to replace it.\n1| before"
                )
            calls.extend(_patch_call(2 * index, patch, guard))
        calls.extend(
            _patch_call(
                2 * index + 1,
                _patch(f"*** Update File: {path}", "@@", "-missing", "+other"),
                {"ok": False, "error": {"code": "text_not_found", "message": "not found"}},
            )
        )
    seed_history(manager.create("main", session_id="s1"), calls)
    manager.close()
    corpus = tmp_path / replay.CORPUS_NAME
    async with replay.replay_dispatcher() as dispatch:
        await replay.export_corpus(live / "sessions.db", corpus, dispatch=dispatch, admit=Filters())

    files = [case["files"][0] for case in replay.read_corpus(corpus)]
    assert [(f["path"], f["content"], f["read"]) for f in files] == [
        (f"cwd/{variant}.txt", "before\n", read)
        for variant in ("old", "previous", "current", "anonymous", "partial")
        for read in (False, variant not in {"anonymous", "partial"})
    ] + [("cwd/write.txt", "before\n", False)]


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["large", "partial", "windows", "shown"])
async def test_replay_discards_the_previous_version_when_a_guard_reports_drift(
    tmp_path: Path, variant: str
) -> None:
    live = tmp_path / "live"
    live.mkdir()
    write_bootstrap_marker(live)
    manager = ChatSessionManager(live)
    path = tmp_path / "data.txt"
    path.write_text("old\n")
    state = FileReadState()
    state.record_read("session-test", path)
    path.write_text("fresh\n" * (1 if variant == "shown" else 420))
    patch = _patch("*** Add File: data.txt", "+replacement")
    if variant == "partial":
        patch = _patch(
            "*** Add File: data.txt", "+replacement", "*** Add File: extra.txt", "+extra"
        )
    read = {"path": path.name}
    first = "1| old\n"
    if variant == "windows":
        first += "[Showing lines 1-1 of 2. Continue with offset=2.]"
    calls = _tool_call(1, "read", read, {"ok": True, "data": {"content": first}})
    calls.extend(_patch_call(2, patch, apply(tmp_path, patch, state=state)))
    if variant == "windows":
        calls.extend(
            _tool_call(
                3,
                "read",
                {**read, "offset": 2},
                {
                    "ok": True,
                    "data": {"content": "2| fresh tail\n"},
                },
            )
        )
    if variant == "shown":
        later = _patch("*** Update File: data.txt", "@@", "-absent", "+other")
    else:
        later = _patch("*** Add File: data.txt", "+replacement")
    calls.extend(_patch_call(4, later, apply(tmp_path, later)))
    seed_history(manager.create("main", session_id="s1"), calls)
    manager.close()
    corpus = tmp_path / replay.CORPUS_NAME
    async with replay.replay_dispatcher() as dispatch:
        await replay.export_corpus(live / "sessions.db", corpus, dispatch=dispatch, admit=Filters())

    assert [case["files"][0]["content"] for case in replay.read_corpus(corpus)] == (
        ["fresh\n"] if variant == "shown" else []
    )


@pytest.mark.asyncio
async def test_replay_refuses_linked_case_directories_without_removing_the_target(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "sentinel.txt"
    sentinel.write_text("kept", encoding="utf-8")
    async with replay.replay_dispatcher() as dispatch:
        linked = dispatch._root / "replay"
        try:
            linked.symlink_to(outside, target_is_directory=True)
        except OSError as error:
            pytest.skip(f"directory symlinks unavailable: {error}")
        try:
            outcome = await dispatch(
                {"path": "note.txt", "content": "blocked"}, {}, set(), tool="write"
            )
            assert not outcome.ok and outcome.error_code == "replay_scope", outcome
            assert list(outside.iterdir()) == [sentinel]
            assert sentinel.read_text(encoding="utf-8") == "kept"
        finally:
            linked.unlink()
        # A link at the final file target is rejected before reconstruction too.
        workspace = linked / str(dispatch._count + 1)
        (workspace / "cwd").mkdir(parents=True)
        alias = workspace / "cwd" / "alias.txt"
        alias.symlink_to(sentinel)
        try:
            outcome = await dispatch(
                {"path": "alias.txt", "content": "blocked"}, {}, set(), tool="write"
            )
            assert not outcome.ok and outcome.error_code == "replay_scope", outcome
            assert alias.is_symlink()
            assert sentinel.read_text(encoding="utf-8") == "kept"
        finally:
            alias.unlink()
            alias.parent.rmdir()
            workspace.rmdir()


def test_definitions_summary_counts_on_demand_tools_apart_from_the_tool_list() -> None:
    def tool(name: str, tokens: int, *, offered: bool = True, on_demand: bool = False) -> Any:
        return definitions.ToolDefinition(name, {"name": name}, tokens, offered, on_demand)

    view = definitions.AgentView(
        "main",
        100,
        (
            definitions.PromptBlock("core:soul", "Soul.", 70),
            definitions.PromptBlock("tool:load_tools", "Loaded on demand.", 30),
        ),
        (
            tool("read", 10),
            tool("load_tools", 5),
            tool("web_search", 40, on_demand=True),
            tool("status", 20, offered=False),
        ),
    )

    lines = definitions.summary(view).splitlines()

    assert lines[0] == (
        "Agent main: System Prompt 100 tokens, 2 Tool definitions 15 tokens, "
        "together 115 tokens (estimates)"
    )
    assert lines[1] == (
        "1 On-demand Tools: listed in block tool:load_tools (30 tokens); "
        "their definitions (40 tokens) load with load_tools"
    )
    assert [line.split()[0] for line in lines[-4:]] == [
        "load_tools",
        "read",
        "~web_search",
        "*status",
    ]


def test_definitions_show_the_model_facing_shell_name(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["definitions", "--show", "bash"]) == 0

    output = capsys.readouterr().out
    assert f"== Tool {model_tool_name('bash')} " in output
    definition = json.loads(output.split("-- as sent\n", 1)[1])
    assert definition["name"] == model_tool_name("bash")

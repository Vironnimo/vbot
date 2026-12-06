"""The vbot-docs Session script reads canonical Session history read-only."""

import asyncio
import builtins
import importlib.util
import json
import sqlite3
import sys
from compression import zstd
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from core.chat import ChatMessage
from core.chat.content_blocks import TextBlock
from core.chat.messages import ToolCall
from core.sessions import ChatSessionManager

pytestmark = pytest.mark.usefixtures("current_format_data_directory")

SCRIPT_PATH = Path(__file__).resolve().parents[3] / "resources/skills/vbot-docs/scripts/sessions.py"


def _load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("vbot_docs_sessions", SCRIPT_PATH)
    if spec is None or spec.loader is None:
        raise AssertionError(f"Unable to load {SCRIPT_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = previous
    return module


def test_sessions_script_reads_scope_current_history_forks_blocks_and_exact_results(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("VBOT_RUN_AGENT_ID", "VBOT_RUN_SESSION_ID", "VBOT_RUN_PROJECT_ID"):
        monkeypatch.delenv(name, raising=False)
    sessions = ChatSessionManager(tmp_path)
    session = sessions.create("agent-id", session_id="session-id")
    obsolete = ChatMessage.user("old discarded text")
    user = ChatMessage.user([TextBlock(type="text", text="Unicode Grüße")])
    assistant = ChatMessage.assistant(
        model="test",
        content="answer",
        tool_calls=[ToolCall(id="call", name="bash", arguments={"command": "y" * 12_000})],
    )
    result = ChatMessage.tool(
        tool_call_id="call",
        name="bash",
        content="prefix " * 500 + "exact fragment\n" + "x" * 12_000,
    )
    session.append(obsolete)
    session.apply_edit(obsolete.id, [user])
    session.append_many([assistant, result])
    sessions.create("agent-id", session_id="session-id", project_id="other").append(
        ChatMessage.user("wrong Project")
    )
    fork = asyncio.run(sessions.fork(session.address))
    fork.append(ChatMessage.assistant(model="test", content="fork only"))
    script = _load_script()

    def run(*arguments: str) -> tuple[str, list[dict[str, Any]]]:
        assert script.main([*arguments, "--data-dir", str(tmp_path)]) == 0
        summary, *lines = capsys.readouterr().out.splitlines()
        return summary, [json.loads(line) for line in lines]

    try:
        database = script._open(tmp_path / "sessions.db")
        with pytest.raises(sqlite3.OperationalError):
            database.execute("DELETE FROM entries")
        assert database.execute(
            "SELECT count(*) FROM entry_text WHERE content_zstd IS NOT NULL"
        ).fetchone()[0]
        assert database.execute(
            "SELECT count(*) FROM tool_call_payloads WHERE arguments_json_zstd IS NOT NULL"
        ).fetchone()[0]
        database.close()

        _, transcript = run("transcript", "--agent", "agent-id", "--session", "session-id")
        assert [item["message_id"] for item in transcript] == [user.id, assistant.id]
        assert transcript[0]["content"][0]["text"] == "Unicode Grüße"
        [call] = transcript[1]["tool_calls"]
        assert call["name"] == "bash"
        assert call["arguments"].startswith('{"command":"yyy') and call["arguments"].endswith("...")
        summary, first_page = run(
            "transcript", "--agent", "agent-id", "--session", "session-id", "--limit", "1"
        )
        assert f"--after-seq {first_page[0]['seq']}" in summary

        _, hits = run("search", "EXACT fragment", "--agent", "agent-id", "--session", "session-id")
        assert [item["message_id"] for item in hits] == [result.id]
        assert len(hits[0]["preview"]) == 2000
        assert "exact fragment" in hits[0]["preview"]
        assert hits[0]["generation_id"] == transcript[0]["generation_id"]
        _, unicode_hits = run("search", "grüsse", "--agent", "agent-id", "--session", "session-id")
        assert [item["message_id"] for item in unicode_hits] == [user.id]

        _, exact = run(
            "result",
            "--agent",
            "agent-id",
            "--session",
            "session-id",
            "--seq",
            str(hits[0]["seq"]),
            "--generation",
            hits[0]["generation_id"],
        )
        assert exact[0]["content"] == result.content
        assert call["result_seq"] == hits[0]["seq"]

        # Inside a Run the script defaults to the Run's Session; a fork reads the
        # history it shares with its origin, then its own.
        monkeypatch.setenv("VBOT_RUN_AGENT_ID", "agent-id")
        monkeypatch.setenv("VBOT_RUN_SESSION_ID", fork.id)
        _, forked = run("transcript")
        assert [item["message_id"] for item in forked[:2]] == [user.id, assistant.id]
        assert [item["content"] for item in forked[2:]] == ["fork only"]
        assert {item["generation_id"] for item in forked} != {transcript[0]["generation_id"]}
        _, across = run("search", "exact fragment", "--all-sessions")
        assert {item["session_id"] for item in across} == {"session-id", fork.id}
        # result takes its Session from the generation, not from the Run's Session.
        _, generation_named = run(
            "result", "--seq", str(hits[0]["seq"]), "--generation", hits[0]["generation_id"]
        )
        assert generation_named[0]["content"] == result.content

        assert (
            script.main(
                [
                    "transcript",
                    "--agent",
                    "agent-id@other",
                    "--session",
                    "missing",
                    "--data-dir",
                    str(tmp_path),
                ]
            )
            == 2
        )
        assert "vbot session list agent-id@other --all" in capsys.readouterr().err
    finally:
        sessions.close()


def _write_searchable_fixture(
    data_dir: Path, frame: bytes | None = None, *, plain: str | None = None
) -> None:
    data_dir.mkdir()
    database = sqlite3.connect(data_dir / "sessions.db")
    try:
        database.executescript(
            """
CREATE TABLE sessions (session_key, generation_id, session_id, project_id, agent_id, state);
CREATE TABLE entries (entry_key, session_key, seq, entry_id, role, created_at, superseded_at_seq);
CREATE TABLE session_lineage (session_key, ancestor_key, from_seq, upto_seq, as_of_seq);
CREATE TABLE entry_text (entry_key, content, search_text);
INSERT INTO sessions VALUES (1, 'generation', 'session', '', 'agent', 'live');
INSERT INTO entries VALUES (2, 1, 0, 'message', 'user', '2026-12-01T00:00:00Z', NULL);
INSERT INTO entry_text VALUES (2, 'Legacy text', NULL);
"""
        )
        if frame is not None:
            database.execute("ALTER TABLE entry_text ADD COLUMN content_zstd BLOB")
            database.execute("UPDATE entry_text SET content = ?, content_zstd = ?", (plain, frame))
            database.commit()
    finally:
        database.close()


def _search(data_dir: Path, script: ModuleType) -> int:
    result: int = script.main(
        [
            "search",
            "legacy",
            "--agent",
            "agent",
            "--session",
            "session",
            "--data-dir",
            str(data_dir),
        ]
    )
    return result


def test_search_reads_snapshots_without_compression_columns(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    legacy = tmp_path / "legacy"
    _write_searchable_fixture(legacy)
    assert _search(legacy, _load_script()) == 0
    _, hit = capsys.readouterr().out.splitlines()
    assert json.loads(hit)["preview"] == "Legacy text"


_CHECKSUM: dict[int, int] = {zstd.CompressionParameter.checksum_flag: 1}
_GOOD_FRAME = zstd.compress(b"legacy and compressed", options=_CHECKSUM)


@pytest.mark.parametrize(
    ("frame", "declare_limit", "plain"),
    [
        pytest.param(_GOOD_FRAME * 2, None, None, id="concatenated"),
        pytest.param(
            zstd.compress(b"legacy", options={zstd.CompressionParameter.checksum_flag: 0}),
            None,
            None,
            id="without-checksum",
        ),
        pytest.param(
            zstd.compress(
                b"legacy",
                options={**_CHECKSUM, zstd.CompressionParameter.content_size_flag: 0},
            ),
            None,
            None,
            id="unknown-size",
        ),
        pytest.param(_GOOD_FRAME, 8, None, id="declared-size-above-limit"),
        pytest.param(
            zstd.compress(b"legacy\xff", options=_CHECKSUM), None, None, id="invalid-utf8"
        ),
        pytest.param(_GOOD_FRAME, None, "{}", id="arguments-placeholder-in-content"),
    ],
)
def test_search_rejects_invalid_compressed_text(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    frame: bytes,
    declare_limit: int | None,
    plain: str | None,
) -> None:
    data_dir = tmp_path / "invalid"
    _write_searchable_fixture(data_dir, frame, plain=plain)
    script = _load_script()
    if declare_limit is not None:
        monkeypatch.setattr(script, "_MAX_TEXT_BYTES", declare_limit)

    assert _search(data_dir, script) == 1
    captured = capsys.readouterr()
    assert not captured.out
    assert "Stored compressed Session text is invalid" in captured.err


def test_compressed_text_names_the_required_interpreter_when_zstd_is_unavailable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "compressed"
    _write_searchable_fixture(data_dir, _GOOD_FRAME)
    script = _load_script()
    import_module = builtins.__import__

    def missing_zstd(name, *args, **kwargs):
        if name == "compression":
            raise ImportError("fixture interpreter has no Zstd module")
        return import_module(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", missing_zstd)
    assert _search(data_dir, script) == 2
    captured = capsys.readouterr()
    assert not captured.out
    assert "Python 3.14 or later with Zstd support" in captured.err

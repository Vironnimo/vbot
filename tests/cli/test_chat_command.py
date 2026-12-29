"""Tests for ``vbot chat``: Session choice, overrides, the followed Run and its report."""

from __future__ import annotations

import io
import json
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import ANY

import httpx
import pytest

from cli import chat_management, main
from cli._server_target import ServerInstance, resolve_instance, selected_server_url
from cli.parser import parse_args
from tests.cli.cli_test_support import FakeRpc, RunCli

RUN_ID = "run-1"
SSE_URL = f"/api/runs/{RUN_ID}/events"
MODEL = "openai/gpt-5"
LATEST_SESSIONS = {
    "agent_id": "main",
    "limit": 1,
    "include_subagents": False,
    "include_memory_reflections": False,
    "include_skill_reflections": False,
    "include_cron": False,
    "include_channels": False,
}


def event(sequence: int, kind: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"sequence": sequence, "run_id": RUN_ID, "type": kind, "payload": payload or {}}


def answer(sequence: int, text: str) -> dict[str, Any]:
    message = {"role": "assistant", "content": text, "model": MODEL}
    return event(sequence, "assistant_output", {"message": message})


def text_delta(sequence: int, text: str) -> dict[str, Any]:
    return {
        "sequence": sequence,
        "type": "assistant_output_delta",
        "payload": {"content_delta": text},
    }


def completed(sequence: int) -> dict[str, Any]:
    return event(
        sequence, "run_completed", {"status": "completed", "timing": {"duration_ms": 1234}}
    )


def test_chat_event_reader_stops_prefetching_when_output_stalls() -> None:
    reading = threading.Event()
    overrun = threading.Event()
    closed = threading.Event()

    def source() -> Iterator[dict[str, Any]]:
        try:
            for sequence in range(1, 2_000):
                if sequence == 8:
                    reading.set()
                if sequence == 1_000:
                    overrun.set()
                yield event(sequence, "provider_heartbeat")
        finally:
            closed.set()

    with closing(chat_management._in_background(source())) as events:
        assert next(events)["sequence"] == 1
        assert reading.wait(1)
        assert not overrun.wait(0.1)
    assert closed.wait(1)


# The Run a chat.stream reply starts: what it already recorded, then its SSE stream.
STARTED = [event(1, "run_started"), event(2, "user_message")]
TOOL_RUN = [
    event(3, "provider_request_status", {"state": "waiting", "model": MODEL}),
    event(
        4,
        "tool_call_started",
        {
            "assistant_message_id": "first",
            "tool_call": {"id": "call-1", "name": "read_file", "arguments": {"path": "README.md"}},
        },
    ),
    event(
        5,
        "tool_call_result",
        {
            "tool_call": {"id": "call-1", "name": "read_file"},
            "assistant_message_id": "first",
            "result": {"ok": True, "data": {"content": "# vBot"}},
        },
    ),
    event(6, "model_step_usage", {"usage": {"input_tokens": 100, "output_tokens": 20}}),
    answer(7, "The answer."),
    event(8, "model_step_usage", {"usage": {"input_tokens": 50, "output_tokens": 10}}),
    completed(9),
]


class FakeRunStream:
    """Serves scripted SSE connections of one Run and records each connection's query."""

    def __init__(self) -> None:
        self.queries: list[dict[str, Any]] = []
        self._connections: list[Callable[[], Iterator[str]] | int] = []

    def connection(self, *events: dict[str, Any], interrupt: bool = False) -> FakeRunStream:
        """Queue one connection that sends ``events``, optionally followed by Ctrl-C."""

        def lines() -> Iterator[str]:
            yield ": transport comment"
            yield from ("event: heartbeat", "data: {}", "")
            for item in events:
                yield from (
                    f"id: {item['sequence']}",
                    f"event: {item['type']}",
                    f"data: {json.dumps(item)}",
                    "",
                )
            if interrupt:
                raise KeyboardInterrupt

        self._connections.append(lines)
        return self

    def refuse(self, status: int) -> FakeRunStream:
        """Queue one connection the server answers with an HTTP error status."""
        self._connections.append(status)
        return self

    @contextmanager
    def stream(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any],
        timeout: Any,
        trust_env: bool,
        verify: Any,
        auth: httpx.Auth,
    ) -> Iterator[SimpleNamespace]:
        assert (method, trust_env) == ("GET", False)
        assert url.endswith(SSE_URL)
        self.queries.append(dict(params))
        if not self._connections:
            raise AssertionError(f"unexpected Run event stream connection {params}")
        lines = self._connections.pop(0)
        if isinstance(lines, int):
            yield SimpleNamespace(status_code=lines, iter_lines=lambda: iter(()))
        else:
            yield SimpleNamespace(status_code=200, iter_lines=lines)


@pytest.fixture
def run_stream(monkeypatch: pytest.MonkeyPatch) -> FakeRunStream:
    fake = FakeRunStream()
    monkeypatch.setattr(httpx, "stream", fake.stream)
    return fake


def reply_run(rpc: FakeRpc, session_id: str) -> None:
    rpc.reply(
        "chat.stream",
        {
            "run_id": RUN_ID,
            "session_id": session_id,
            "status": "running",
            "events": STARTED,
            "sse_url": SSE_URL,
        },
    )


@pytest.mark.parametrize(
    ("flags", "overrides", "project"),
    [
        pytest.param((), None, {}, id="no-overrides"),
        pytest.param(
            ("--model", MODEL, "--thinking-effort", "high", "--temperature", "0.2"),
            {"model": MODEL, "thinking_effort": "high", "temperature": 0.2},
            {},
            id="overrides",
        ),
        pytest.param(
            ("--project", "vbot"), None, {"working_project_id": "vbot"}, id="in-a-project"
        ),
        pytest.param(
            ("--ssh", "lab", "/work"),
            None,
            {"ssh_directory": {"host": "lab", "path": "/work"}},
            id="ssh",
        ),
        pytest.param(("--workspace",), None, {"working_project_id": None}, id="in-the-workspace"),
        pytest.param(("--ephemeral",), None, {"ephemeral": True}, id="ephemeral"),
        # The words of other chat CLIs reach the same Ephemeral Session.
        pytest.param(("--temporary",), None, {"ephemeral": True}, id="temporary-alias"),
    ],
)
def test_chat_starts_a_session_and_prints_the_answer(
    rpc: FakeRpc,
    run_stream: FakeRunStream,
    run_cli: RunCli,
    flags: tuple[str, ...],
    overrides: dict[str, Any] | None,
    project: dict[str, Any],
) -> None:
    reply_run(rpc, "s-new")
    run_stream.connection(*TOOL_RUN)

    code, out, err = run_cli("chat", "What is vBot?", *flags)

    assert code == 0
    assert out == "The answer.\n"
    # The server creates the Session with the accepted message; none is created up front.
    # Without --project or --workspace it works in the Agent's default Project.
    new_session = {"agent_overrides": overrides} if overrides else {}
    new_session.update(project)
    assert rpc.calls == [
        (
            "chat.stream",
            {
                "agent_id": "main",
                "content": "What is vBot?",
                "reply_surface": "cli",
                "new_session": new_session,
                "input_id": ANY,
            },
        ),
    ]
    # Events the chat.stream reply already carried are not requested again.
    assert run_stream.queries == [{"after_sequence": 2, "compact_deltas": True}]
    kind = "Ephemeral Session" if "ephemeral" in project else "Session"
    assert f"completed in {kind} s-new (Agent main, Model {MODEL})" in err
    assert ("deleted permanently 24 hours after its last message" in err) is (
        "ephemeral" in project
    )
    assert "Continue: vbot chat --session s-new " in err
    assert err.rstrip().endswith("<message>")
    assert ("Session overrides:" in err) is bool(overrides)


@pytest.mark.parametrize(
    ("flags", "saved"),
    [
        pytest.param((), None, id="keeps-saved-overrides"),
        pytest.param(("--temperature", "0.5"), {"temperature": 0.5}, id="updates-overrides"),
    ],
)
def test_chat_continue_uses_the_latest_session_and_saves_only_given_overrides(
    rpc: FakeRpc,
    run_stream: FakeRunStream,
    run_cli: RunCli,
    flags: tuple[str, ...],
    saved: dict[str, Any] | None,
) -> None:
    rpc.reply("session.list", {"sessions": [{"id": "s-latest"}, {"id": "s-older"}]})
    rpc.reply(
        "session.set_agent_overrides",
        {
            "agent_id": "main",
            "session_id": "s-latest",
            "agent_overrides": {"model": MODEL, **(saved or {})},
        },
    )
    reply_run(rpc, "s-latest")
    run_stream.connection(answer(3, "Continued."), completed(4))

    code, out, _err = run_cli("chat", "-c", "Go on", *flags)

    assert code == 0
    assert out == "Continued.\n"
    assert rpc.params("session.list") == LATEST_SESSIONS
    expected_overrides = [
        (
            "session.set_agent_overrides",
            {"agent_id": "main", "session_id": "s-latest", "agent_overrides": saved},
        )
    ]
    assert [call for call in rpc.calls if call[0] == "session.set_agent_overrides"] == (
        expected_overrides if saved else []
    )
    assert rpc.params("chat.stream")["session_id"] == "s-latest"


@pytest.mark.parametrize(
    ("server_says", "note"),
    [
        pytest.param(True, False, id="ephemeral-session"),
        pytest.param(False, True, id="normal-session"),
    ],
)
def test_chat_ephemeral_names_a_new_session_and_a_continued_one_keeps_its_kind(
    rpc: FakeRpc, run_stream: FakeRunStream, run_cli: RunCli, server_says: bool, note: bool
) -> None:
    rpc.reply(
        "chat.stream",
        {
            "run_id": RUN_ID,
            "session_id": "s-given",
            "status": "running",
            "events": STARTED,
            "sse_url": SSE_URL,
            "ephemeral": server_says,
        },
    )
    run_stream.connection(answer(3, "Continued."), completed(4))

    code, _out, err = run_cli("chat", "--session", "s-given", "--ephemeral", "Go on")

    assert code == 0
    assert "new_session" not in rpc.params("chat.stream")
    assert ("completed in Ephemeral Session s-given" in err) is server_says
    assert ("Note: Session s-given is not ephemeral" in err) is note


def test_chat_ephemeral_with_continue_is_a_usage_error(rpc: FakeRpc, run_cli: RunCli) -> None:
    with pytest.raises(SystemExit) as exit_info:
        run_cli("chat", "-c", "--ephemeral", "Go on")

    assert exit_info.value.code == 2
    assert rpc.calls == []


@pytest.mark.parametrize("prompt", [("Compare these",), ()], ids=["with-text", "files-only"])
def test_chat_sends_attached_files_as_content_blocks(
    rpc: FakeRpc,
    run_stream: FakeRunStream,
    run_cli: RunCli,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    prompt: tuple[str, ...],
) -> None:
    # A terminal stdin supplies no text: the files alone are the message.
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
    image, notes = tmp_path / "screen.png", tmp_path / "Notizen.md"
    image.write_bytes(b"\x89PNG\r\n\x1a\nimage")
    notes.write_text("# Ärger", encoding="utf-8")
    for attachment_id, name, media_type in (
        ("att_image", "screen.png", "image/png"),
        ("att_notes", "Notizen.md", "text/markdown"),
    ):
        rpc.respond(
            "upload",
            {
                "attachment_id": attachment_id,
                "filename": name,
                "media_type": media_type,
                "size_bytes": 10,
            },
        )
    reply_run(rpc, "s-new")
    run_stream.connection(answer(3, "Both differ."), completed(4))

    code, out, _err = run_cli(
        "chat", "--attach", str(image), "--attach", str(notes), "--json", *prompt
    )

    assert code == 0, _err
    uploads = [params for method, params in rpc.calls if method == "upload"]
    assert uploads == [
        {"filename": "screen.png", "data": image.read_bytes()},
        {"filename": "Notizen.md", "data": notes.read_bytes()},
    ]
    text = [{"type": "text", "text": "Compare these"}] if prompt else []
    assert rpc.params("chat.stream")["content"] == [
        *text,
        {
            "type": "media",
            "attachment_id": "att_image",
            "filename": "screen.png",
            "media_type": "image/png",
        },
        {
            "type": "file",
            "attachment_id": "att_notes",
            "filename": "Notizen.md",
            "media_type": "text/markdown",
        },
    ]
    assert [item["attachment_id"] for item in json.loads(out)["attachments"]] == [
        "att_image",
        "att_notes",
    ]


@pytest.mark.parametrize("refusal", ["missing-file", "server-refuses"])
def test_chat_sends_nothing_when_an_attachment_cannot_be_uploaded(
    rpc: FakeRpc, run_cli: RunCli, tmp_path: Path, refusal: str
) -> None:
    archive = tmp_path / "setup.exe"
    if refusal == "server-refuses":
        archive.write_bytes(b"MZ")
        rpc.respond("upload", {"detail": "File type is not allowed"}, status=415)

    code, out, err = run_cli("chat", "--json", "--attach", str(archive), "Install this")

    assert code == 1
    assert "chat.stream" not in rpc.methods
    assert "No message was sent." in err
    report = json.loads(out)
    assert report["status"] == "failed" and report["error"] in err
    assert report["input_id"] is None
    assert ("does not exist" in err) is (refusal == "missing-file")
    assert ("File type is not allowed" in err) is (refusal == "server-refuses")


@pytest.mark.parametrize(
    ("flags", "session"),
    [
        pytest.param((), None, id="new-conversation"),
        pytest.param(("--session", "s-given"), "s-given", id="session"),
        pytest.param(("-c",), "s-latest", id="continue"),
    ],
)
def test_chat_without_a_message_in_an_interactive_terminal_opens_the_tui(
    rpc: FakeRpc,
    run_cli: RunCli,
    monkeypatch: pytest.MonkeyPatch,
    flags: tuple[str, ...],
    session: str | None,
) -> None:
    from cli import _dispatch_tui

    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    opened: list[Any] = []

    def open_tui(args: Any, _instance: Any) -> int:
        opened.append(args)
        return 0

    monkeypatch.setattr(_dispatch_tui, "dispatch_tui_command", open_tui)
    rpc.reply("session.list", {"sessions": [{"id": "s-latest"}]})

    code, _out, _err = run_cli("chat", "--agent", "coder", *flags)

    assert code == 0
    assert [(args.agent, args.session, args.project) for args in opened] == [
        ("coder", session, None)
    ]
    assert "chat.stream" not in rpc.methods


def test_chat_continue_without_a_conversation_starts_a_new_session(
    rpc: FakeRpc, run_stream: FakeRunStream, run_cli: RunCli
) -> None:
    rpc.reply("session.list", {"sessions": []})
    reply_run(rpc, "s-new")
    run_stream.connection(answer(3, "Started."), completed(4))

    code, out, err = run_cli("chat", "--agent", "coder@vbot", "-c", "Go on")

    assert code == 0
    assert out == "Started.\n"
    assert rpc.methods == ["session.list", "chat.stream"]
    assert rpc.params("chat.stream") == {
        "reply_surface": "cli",
        "agent_id": "coder@vbot",
        "content": "Go on",
        "new_session": {},
        "input_id": ANY,
    }
    assert "s-new" in err


@pytest.mark.parametrize(("argv", "agent"), [(("chat",), False), (("chat", "-"), True)])
def test_chat_reads_the_message_from_piped_stdin(
    rpc: FakeRpc,
    run_stream: FakeRunStream,
    run_cli: RunCli,
    monkeypatch: pytest.MonkeyPatch,
    argv: tuple[str, ...],
    agent: bool,
) -> None:
    stdin = "/new\r\n  second line\r\n" if agent else "Summarize this\nsecond line\n"
    if agent:
        monkeypatch.setenv("VBOT_RUN_AGENT_ID", "worker")
        monkeypatch.setenv("VBOT_RUN_SESSION_ID", "agent-session")
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
    reply_run(rpc, "s-given")
    run_stream.connection(answer(3, "Summary."), completed(4))

    code, _out, _err = run_cli(*argv, "--session", "s-given")

    assert code == 0
    assert rpc.params("chat.stream") == {
        "reply_surface": "cli",
        "agent_id": "main",
        "session_id": "s-given",
        "content": stdin if agent else stdin.rstrip("\n"),
        **({"content_mode": "message"} if agent else {}),
        "input_id": ANY,
    }


@pytest.mark.parametrize("valid_file", [True, False])
def test_chat_prompt_file_is_decoded_before_sending(
    rpc: FakeRpc,
    run_stream: FakeRunStream,
    run_cli: RunCli,
    tmp_path: Path,
    valid_file: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VBOT_RUN_AGENT_ID", "worker")
    monkeypatch.setenv("VBOT_RUN_SESSION_ID", "agent-session")
    prompt = "/new\r\nPrüfe den Build.\r\n"
    source = tmp_path / "prompt.txt"
    source.write_bytes(prompt.encode("utf-16") if valid_file else b"\xffnot-valid")
    reply_run(rpc, "s-given")
    run_stream.connection(answer(3, "Fertig."), completed(4))

    code, out, _err = run_cli("chat", "--json", "--file", str(source), "--session", "s-given")

    assert code == (0 if valid_file else 2)
    if valid_file:
        params = rpc.params("chat.stream")
        assert params["content_mode"] == "message" and params["content"] == prompt
    else:
        report = json.loads(out)
        assert report["status"] == "failed" and report["error"]
        assert report["session_id"] == "s-given" and report["run_id"] is None
        assert rpc.calls == []
        assert run_stream.queries == []


def test_chat_without_a_message_on_a_terminal_is_a_usage_error(
    rpc: FakeRpc, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))

    with pytest.raises(SystemExit) as exit_info:
        run_cli("chat", "--session", "s-given")

    assert exit_info.value.code == 2
    assert rpc.calls == []

    code, out, _err = run_cli("chat", "--json", "-")
    assert code == 2 and json.loads(out)["status"] == "failed"
    assert rpc.calls == []

    closed = io.StringIO()
    closed.close()
    monkeypatch.setattr(sys, "stdin", closed)
    for inputs in ((), ("-",)):
        code, out, _err = run_cli("chat", "--json", *inputs)
        assert code == 2 and json.loads(out)["status"] == "failed"
    assert rpc.calls == []


@pytest.mark.parametrize(
    ("terminal", "expected", "json_output"),
    [
        pytest.param(
            event(
                4,
                "run_failed",
                {"status": "failed", "error": "Provider rejected the key\n\x1b[32m\u202e"},
            ),
            "Run run-1 ended failed in Session s-new (Agent main, Model openai/gpt-5): "
            r"Provider rejected the key\n\x1b[32m\u202e",
            False,
            id="failed",
        ),
        pytest.param(
            event(4, "run_interrupted", {"cause": "test\u202e", "error": "failed\x1b[32m"}),
            r"Run run-1 was interrupted (test\u202e)",
            True,
            id="interrupted",
        ),
        pytest.param(
            event(4, "run_cancelled", {"status": "cancelled", "reason": "user"}),
            "Run run-1 was cancelled in Session s-new",
            False,
            id="cancelled",
        ),
    ],
)
def test_chat_reports_an_unsuccessful_run_on_stderr_with_a_failure_exit(
    rpc: FakeRpc,
    run_stream: FakeRunStream,
    run_cli: RunCli,
    terminal: dict[str, Any],
    expected: str,
    json_output: bool,
) -> None:
    reply_run(rpc, "s-new")
    run_stream.connection(
        event(3, "provider_request_status", {"state": "waiting", "model": MODEL}), terminal
    )

    code, out, err = run_cli("chat", "Hello", *(["--json"] if json_output else []))

    assert code == 1
    if json_output:
        assert json.loads(out)["error"] == terminal["payload"]["error"]
    else:
        assert out == ""
    assert expected in err
    assert "\x1b" not in err and "\u202e" not in err


def test_chat_reports_a_queued_message_without_waiting(
    rpc: FakeRpc, run_stream: FakeRunStream, run_cli: RunCli
) -> None:
    rpc.reply("session.list", {"sessions": [{"id": "s-busy"}]})
    rpc.reply("chat.stream", {"queued": True, "item": {"id": "queue-7", "content": "Go on"}})

    code, out, err = run_cli("chat", "-c", "Go on")

    assert code == 1
    assert out == ""
    assert run_stream.queries == []
    assert "Session s-busy is busy with another Run" in err
    assert "queued as queue-7" in err


@pytest.mark.parametrize(
    ("flags", "session", "outcome"),
    [
        pytest.param(
            ("--session", "s-given"),
            {"session_id": "s-given"},
            "status handled in Session s-given",
            id="existing-session",
        ),
        # A session-less command for a new Session creates none, so none is named.
        pytest.param((), {}, "status handled without a Session", id="new-session"),
    ],
)
def test_chat_prints_a_slash_command_reply(
    rpc: FakeRpc,
    run_stream: FakeRunStream,
    run_cli: RunCli,
    flags: tuple[str, ...],
    session: dict[str, str],
    outcome: str,
) -> None:
    rpc.reply(
        "chat.stream",
        {
            "command_handled": True,
            "reply": "Agent main: idle",
            "output": "toast",
            "data": {"command": "status"},
        }
        | session,
    )

    code, out, err = run_cli("chat", *flags, "/status")

    assert code == 0
    assert out == "Agent main: idle\n"
    assert run_stream.queries == []
    assert outcome in err
    assert ("Continue:" in err) is bool(session)


@pytest.mark.parametrize("silent", [False, True], ids=["answer", "silent-ending"])
def test_chat_json_reports_the_run_as_one_object(
    rpc: FakeRpc, run_stream: FakeRunStream, run_cli: RunCli, silent: bool
) -> None:
    reply_run(rpc, "s-new")
    data = {"Zone A": 4, "Zone  A": [{"part": "Part\u00a0 47"}]}
    run_stream.connection(
        *TOOL_RUN[:4],
        # Another Model step can reuse the call id for a different Tool.
        event(
            7,
            "tool_call_started",
            {
                "assistant_message_id": "second",
                "tool_call": {"id": "call-1", "name": "search", "arguments": {"query": "vBot"}},
            },
        ),
        event(
            8,
            "tool_call_result",
            {
                "assistant_message_id": "second",
                "tool_call": {"id": "call-1", "name": "search"},
                "result": {"ok": True, "data": data},
            },
        ),
        text_delta(9, "The answer."),
        answer(10, "The answer."),
        {**TOOL_RUN[-2], "sequence": 11},
        *([answer(12, " [SILENT] ")] if silent else []),
        completed(13 if silent else 12),
    )

    code, out, _err = run_cli("chat", "--json", "--model", MODEL, "What is vBot?")

    assert code == 0
    assert json.loads(out) == {
        "agent_id": "main",
        "session_id": "s-new",
        "ephemeral": False,
        "attachments": [],
        "run_id": RUN_ID,
        "status": "completed",
        "model": MODEL,
        "message": "" if silent else "The answer.",
        "tool_calls": [
            {
                "id": "call-1",
                "name": "read_file",
                "arguments": {"path": "README.md"},
                "is_error": False,
                "error": None,
                "result_preview": '{"content":"# vBot"}',
            },
            {
                "id": "call-1",
                "name": "search",
                "arguments": {"query": "vBot"},
                "is_error": False,
                "error": None,
                "result_preview": json.dumps(data, ensure_ascii=False, separators=(",", ":")),
            },
        ],
        "usage": {"input_tokens": 150, "output_tokens": 30},
        "duration_ms": 1234,
        "error": None,
        "agent_overrides": {"model": MODEL},
        "queue_item": None,
        "command": None,
        "input_id": rpc.params("chat.stream")["input_id"],
    }


@pytest.mark.parametrize(
    ("prompt", "caller", "explicit", "refused", "attempts"),
    [
        ("Hello", "human", False, False, 2),
        ("/status", "human", False, False, 1),
        ("Hello", "human", False, True, 1),
        ("/new", "shell", False, False, 2),
        ("/new", "app", False, False, 2),
        ("/new", "shell", True, False, 1),
        ("/unknown", "human", True, True, 1),
    ],
)
def test_chat_retries_only_ordinary_unknown_submissions(
    rpc: FakeRpc,
    run_stream: FakeRunStream,
    instance: ServerInstance,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    prompt: str,
    caller: str,
    explicit: bool,
    refused: bool,
    attempts: int,
) -> None:
    if caller == "shell":
        monkeypatch.setenv("VBOT_RUN_AGENT_ID", "worker")
        monkeypatch.setenv("VBOT_RUN_SESSION_ID", "agent-session")
    if refused:
        rpc.fail("chat.stream", "input_conflict", "Input already used for different content")
    else:
        rpc.respond("chat.stream", [])
        reply_run(rpc, "s-new")
    if attempts == 2:
        run_stream.connection(answer(3, "Recovered."), completed(4))

    argv = ["chat", *(["--command"] if explicit else []), prompt]
    code = main.run(
        argv, app_instance=instance if caller == "app" else None, resolve=lambda **_target: instance
    )
    out, _err = capsys.readouterr()

    assert code == (0 if attempts == 2 else 1)
    assert len(rpc.calls) == attempts
    params = rpc.calls[0][1]
    assert params["content"] == prompt
    if explicit:
        assert params["content_mode"] == "command"
    elif caller != "human":
        assert params["content_mode"] == "message"
    else:
        assert "content_mode" not in params
    if explicit or (caller == "human" and prompt.startswith("/")):
        assert "input_id" not in params
    else:
        assert isinstance(params["input_id"], str) and params["input_id"]
    if attempts == 2:
        assert rpc.calls[1][1] == params
        assert out == "Recovered.\n"


@pytest.mark.parametrize(
    ("run_id", "available", "failed_read"),
    [(None, True, False), (RUN_ID, True, False), (RUN_ID, False, False), (RUN_ID, True, True)],
)
@pytest.mark.parametrize("answer_text", ["Earlier answer", "[SILENT]"])
def test_chat_reconciles_a_historical_receipt_without_new_work(
    rpc: FakeRpc,
    run_cli: RunCli,
    run_id: str | None,
    available: bool,
    failed_read: bool,
    answer_text: str,
) -> None:
    rpc.respond("chat.stream", [])
    receipt: dict[str, Any] = {
        "accepted": True,
        "session_id": "s-new",
        "input_state": "removed" if run_id is None else "run",
        "session_available": available,
        "agent_id": "renamed",
    }
    if run_id:
        receipt["run_id"] = run_id
        rpc.reply("chat.run_result", {"found": True, "content": answer_text, "truncated": True})
    rpc.reply("chat.stream", receipt)
    if failed_read:
        rpc.fail("chat.timeline", "internal_error", "test sentinel")
    else:
        rpc.reply("chat.timeline", {"items": []})
    rpc.reply("chat.queue_list", {"items": []})

    code, out, err = run_cli(
        "chat", "--json", "--wait", "0", "--session", "previous-address", "Hello"
    )

    assert code == (1 if failed_read else 0)
    assert "previous-address" not in err
    report = json.loads(out)
    assert report["status"] == "accepted"
    assert report["run_id"] == run_id
    assert report["input_state"] == receipt["input_state"]
    assert report["input_id"] == rpc.calls[0][1]["input_id"]
    assert rpc.calls[0] == rpc.calls[1]
    assert rpc.methods == ["chat.stream", "chat.stream"] + (
        ["chat.timeline", "chat.queue_list"] + (["chat.run_result"] if run_id else [])
        if available
        else []
    )
    assert report["agent_id"] == "renamed"
    assert report["session_id"] == "s-new"
    assert report["session_available"] is available
    if available and run_id:
        assert report["next_command"].startswith(
            f"vbot session wait s-new --agent renamed --run {run_id} "
        )
    else:
        assert "next_command" not in report
    if available:
        assert rpc.params("chat.timeline")["agent_id"] == "renamed"
        assert rpc.params("chat.timeline")["session_id"] == "s-new"
    assert report["message"] == (
        answer_text if run_id and available and answer_text != "[SILENT]" else ""
    )
    assert "[SILENT]" not in out
    assert report["truncated"] is bool(run_id and available)
    if run_id and available and not failed_read and answer_text != "[SILENT]":
        code, out, err = run_cli("chat", "--output", "plain", "Hello")
        assert code == 0 and out == f"{answer_text}\n"
        assert f"vbot session show s-new --agent renamed --run {run_id} " in err
        assert "--port 8420" in err


@pytest.mark.parametrize("failure", ["overrides", "submission", "retry"])
def test_chat_reports_saved_overrides_and_submission_outcome_after_failure(
    rpc: FakeRpc, run_cli: RunCli, failure: str
) -> None:
    rpc.reply("session.list", {"sessions": [{"id": "s-old"}]})
    if failure == "overrides":
        rpc.fail("session.set_agent_overrides", "model_not_found", "Model missing")
    else:
        rpc.reply("session.set_agent_overrides", {"agent_overrides": {"model": MODEL}})
    if failure == "retry":
        rpc.respond("chat.stream", [])
    rpc.fail("chat.stream", "agent_not_found", "Agent missing")
    code, out, err = run_cli("chat", "-c", "--model", MODEL, "--json", "Hello")
    assert code == 1
    report = json.loads(out)
    assert report["session_id"] == "s-old" and report["error"] in err
    assert report["status"] == ("unknown" if failure == "retry" else "failed")
    if failure == "overrides":
        assert "chat.stream" not in rpc.methods
        assert report["input_id"] is None and report["agent_overrides"] is None
    else:
        assert report["agent_overrides"] == {"model": MODEL} and MODEL in err
        assert report["input_id"] == rpc.calls[2][1]["input_id"]
    if failure == "retry":
        assert rpc.calls[2] == rpc.calls[3]
        assert "request_state: unknown" in err


def test_chat_reports_tool_calls_errors_and_retries_as_progress_on_stderr(
    rpc: FakeRpc, run_stream: FakeRunStream, run_cli: RunCli
) -> None:
    reply_run(rpc, "s-new")
    retry = {
        "state": "retrying",
        "model": MODEL,
        "attempt": 2,
        "max_attempts": 4,
        "delay_seconds": 1.5,
        "error_kind": "rate_limit",
    }
    failure = {"code": "not_found", "message": "No such file\x1b[32m\u202e"}
    run_stream.connection(
        event(3, "provider_request_status", retry),
        event(
            4,
            "tool_call_started",
            {"tool_call": {"id": "c1", "name": "read_file", "arguments": {"path": "x.md"}}},
        ),
        event(
            5,
            "tool_call_result",
            {
                "tool_call": {"id": "c1", "name": "read_file"},
                "result": {"ok": False, "error": failure},
            },
        ),
        answer(6, "The file is missing."),
        completed(7),
    )

    code, out, err = run_cli("chat", "--output", "human", "Read x.md")

    assert code == 0
    assert out == "The file is missing.\n"
    assert f"Model request of {MODEL} retrying (rate_limit, attempt 2/4, in 1.5s)" in err
    assert 'Tool read_file: {"path":"x.md"}' in err
    assert r"Tool read_file failed: not_found: No such file\x1b[32m\u202e" in err


@pytest.mark.parametrize(
    ("fragments", "text"),
    [
        (("Done.",), "Done."),
        ((" [", "SI", "LENT", "]\n"), " [SILENT]\n"),
        (("[SILENT]", " is a marker."), "[SILENT] is a marker."),
        (("[SI",), "[SI"),
    ],
    ids=["answer", "silent", "marker-in-text", "partial-marker"],
)
def test_chat_streams_answer_text_on_a_terminal_without_repeating_it(
    rpc: FakeRpc,
    run_stream: FakeRunStream,
    run_cli: RunCli,
    monkeypatch: pytest.MonkeyPatch,
    fragments: tuple[str, ...],
    text: str,
) -> None:
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    reply_run(rpc, "s-new")
    run_stream.connection(
        text_delta(3, "Let me "),
        text_delta(4, "check."),
        answer(5, "Let me check."),
        *(text_delta(6 + index, fragment) for index, fragment in enumerate(fragments)),
        answer(6 + len(fragments), text),
        completed(7 + len(fragments)),
    )

    code, out, _err = run_cli("chat", "Check it")

    assert code == 0
    assert out == "Let me check.\n" + ("" if text.strip() == "[SILENT]" else text + "\n")


@pytest.mark.parametrize("prefix", ["", "Result: ", "Result: not "])
def test_session_wait_reconciles_terminal_text_after_a_gap(
    rpc: FakeRpc,
    run_stream: FakeRunStream,
    run_cli: RunCli,
    monkeypatch: pytest.MonkeyPatch,
    prefix: str,
) -> None:
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    rpc.reply("chat.run_result", {"run_id": RUN_ID, "sse_url": SSE_URL, "events": STARTED})
    text = "Result: not approved."
    run_stream.connection(answer(3, "Checking."), text_delta(4, prefix))
    run_stream.connection(text_delta(6, "approved."), answer(7, text), completed(8))

    code, out, _err = run_cli("session", "wait", "s-new", "--run", RUN_ID)

    assert code == 0 and out.splitlines()[-1] == text
    assert out.count(text) == 1
    if prefix + "approved." != text:
        assert len(out.splitlines()) == 4  # Previous step, partial, correction label, answer.


@pytest.mark.parametrize(
    ("mode", "earlier", "final"),
    [
        ("plain", "Monday", "Tuesday"),
        ("json", "Monday", "[SILENT]"),
        ("json", None, "Tuesday"),
        ("terminal", "Tuesday", "Tuesday"),
    ],
)
def test_wait_recovers_a_missing_final_message_once(
    rpc: FakeRpc,
    run_stream: FakeRunStream,
    run_cli: RunCli,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    earlier: str | None,
    final: str,
) -> None:
    monkeypatch.setattr(sys.stdout, "isatty", lambda: mode == "terminal")
    live = {"run_id": RUN_ID, "sse_url": SSE_URL, "session_id": "s-new"}
    rpc.reply("chat.run_result", {**live, "events": STARTED})
    rpc.reply(
        "chat.run_result",
        {
            **live,
            "events": [completed(6)],
            "status": "completed",
            "message": {"role": "assistant", "content": final, "model": MODEL},
        },
    )
    run_stream.connection(answer(3, earlier) if earlier else event(3, "provider_heartbeat"))
    run_stream.connection(completed(6))
    flags = {"plain": ["--output", "plain"], "json": ["--json"], "terminal": []}
    code, out, _err = run_cli(
        "session", "wait", "s-new", "--agent", "coder@project", "--run", RUN_ID, *flags[mode]
    )
    assert code == 0
    if mode == "json":
        report = json.loads(out)
        assert report["events_truncated"] and report["status"] == "completed"
        assert report["message"] == ("" if final == "[SILENT]" else final)
    else:
        assert out == final + "\n"
    assert rpc.methods == ["chat.run_result"] * 2
    assert rpc.calls[0] == rpc.calls[1]
    assert len(run_stream.queries) == 2


@pytest.mark.parametrize("outcome", ["history", "mismatch", "read_error"])
def test_chat_handles_eviction_or_unconfirmed_results_after_a_terminal_gap(
    rpc: FakeRpc,
    run_stream: FakeRunStream,
    run_cli: RunCli,
    outcome: str,
) -> None:
    reply_run(rpc, "s-new")
    run_stream.connection(answer(3, "Provisional"), completed(7))
    if outcome == "read_error":
        rpc.fail("chat.run_result", "unavailable", "Offline")
    else:
        rpc.reply(
            "chat.run_result",
            {
                "run_id": RUN_ID if outcome == "history" else "different",
                "found": True,
                "status": "completed",
                "content": "tail",
                "truncated": True,
            },
        )
    code, out, _err = run_cli("chat", "--json", "Hello")
    report = json.loads(out)
    assert report["events_truncated"] and report["run_id"] == RUN_ID
    assert rpc.methods == ["chat.stream", "chat.run_result"]
    assert rpc.params("chat.run_result") == {
        "agent_id": "main",
        "session_id": "s-new",
        "run_id": RUN_ID,
        "include_live": True,
    }
    if outcome == "history":
        assert code == 0 and report["message"] == "tail"
        assert report["source"] == "history" and report["truncated"]
        assert report["next_command"].startswith(
            "vbot session show s-new --agent main --run run-1 "
        )
    else:
        assert code == 1 and report["status"] == "unknown" and report["error"]
        assert not report["message"]
        assert report["next_command"].startswith(
            "vbot session wait s-new --agent main --run run-1 "
        )


@pytest.mark.parametrize("gap", [False, True])
def test_chat_reconnects_to_the_run_after_the_stream_closes_early(
    rpc: FakeRpc, run_stream: FakeRunStream, run_cli: RunCli, gap: bool
) -> None:
    reply_run(rpc, "s-new")
    run_stream.connection(answer(3, "Part"))
    # A replayed 3 is harmless. A gap after it means Tool history can be incomplete.
    seq = 6 if gap else 4
    run_stream.connection(answer(3, "Part"), answer(seq, "Whole answer."), completed(seq + 1))

    code, out, _err = run_cli("chat", "--json", "Hello")

    assert code == 0
    report = json.loads(out)
    assert report["message"] == "Whole answer."
    assert report.get("events_truncated", False) is gap
    assert run_stream.queries == [
        {"after_sequence": 2, "compact_deltas": True},
        {"after_sequence": 3, "compact_deltas": True},
    ]


@pytest.mark.parametrize(
    ("script", "connections"),
    [
        pytest.param(lambda stream: stream.refuse(404), 1, id="run-unknown"),
        pytest.param(
            lambda stream: stream.connection().connection().connection(), 3, id="no-progress"
        ),
    ],
)
@pytest.mark.parametrize("prefix", ["", "[SI", "[SILENT]"])
def test_chat_reports_a_lost_run_stream_without_resending(
    rpc: FakeRpc,
    run_stream: FakeRunStream,
    run_cli: RunCli,
    script: Callable[[FakeRunStream], object],
    connections: int,
    prefix: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    reply_run(rpc, "s-new")
    if prefix:
        run_stream.connection(text_delta(3, prefix))
    script(run_stream)

    code, out, err = run_cli("chat", "Hello")

    assert code == 1
    assert out == ("[SI\n" if prefix == "[SI" else "")
    assert (
        run_stream.queries
        == ([{"after_sequence": 2, "compact_deltas": True}] if prefix else [])
        + [{"after_sequence": 3 if prefix else 2, "compact_deltas": True}] * connections
    )
    assert rpc.methods == ["chat.stream"]
    assert f"lost the event stream of Run {RUN_ID}" in err
    assert "Next: vbot session wait s-new --agent main --run run-1" in err


@pytest.mark.parametrize("failed", [False, True])
def test_pending_json_reports_only_observed_run_events(
    rpc: FakeRpc, run_cli: RunCli, run_stream: FakeRunStream, failed: bool
) -> None:
    tool = TOOL_RUN[2]["payload"]
    result = (
        {"ok": False, "error": {"code": "refused"}} if failed else {"ok": True, "data": "x" * 600}
    )
    events = [TOOL_RUN[1], event(5, "tool_call_result", {**tool, "result": result}), TOOL_RUN[3]]
    live = {"run_id": RUN_ID, "session_id": "s-new", "sse_url": SSE_URL, "status": "running"}
    rpc.reply("chat.stream", {**live, "events": STARTED + events})
    rpc.reply("chat.run_result", {**live, "events": STARTED + events * 2})
    rpc.reply("chat.run_result", {**live, "events": STARTED + TOOL_RUN})
    wait = ("session", "wait", "s-new", "--run", RUN_ID)
    for args in (("chat", "Hello"), wait):
        code, out, _ = run_cli(*args, "--wait", "0", "--json")
        pending = json.loads(out)
        assert code == 0 and pending["status"] == "pending" and not pending["message"]
        assert pending["events_truncated"] and pending["usage"] == TOOL_RUN[3]["payload"]["usage"]
        (call,) = pending["tool_calls"]
        assert call["is_error"] is failed and call["error"] == result.get("error")
        if not failed:
            assert len(call["result_preview"]) == 500 and call["result_preview"].endswith("...")
    code, out, _ = run_cli(*wait, "--wait", "0", "--json")
    final = json.loads(out)
    assert code == 0 and final["status"] == "completed" and not final.get("events_truncated")
    assert final["usage"] == {"input_tokens": 150, "output_tokens": 30}
    assert rpc.methods == ["chat.stream", "chat.run_result", "chat.run_result"]
    assert not run_stream.queries


def test_chat_wait_deadline_detaches_and_continuation_reads_the_exact_run(
    rpc: FakeRpc,
    run_cli: RunCli,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = threading.Event()
    reads: list[str] = []

    def quiet(*args: Any, **kwargs: Any) -> Iterator[dict[str, Any]]:
        reads.append(kwargs["run_id"])
        release.wait(2)
        yield from ()

    monkeypatch.setattr(chat_management, "stream_run_events", quiet)
    reply_run(rpc, "s-new")
    try:
        code, out, _err = run_cli(
            "chat", "Hello", "--agent", "coder@project", "--wait", "0.05", "--json"
        )
        pending = json.loads(out)
        assert code == 0 and pending["status"] == "pending"
        assert pending["tool_calls"] == [] and pending["usage"] is None
        assert (pending["session_id"], pending["run_id"]) == ("s-new", RUN_ID)
        assert reads == [RUN_ID] and rpc.methods == ["chat.stream"]
    finally:
        release.set()

    import shlex

    next_args = shlex.split(pending["next_command"].replace("\\", "/"))[1:]
    assert next_args[:6] == ["session", "wait", "s-new", "--agent", "coder@project", "--run"]
    assert next_args[6] == RUN_ID and "--json" in next_args
    assert float(next_args[next_args.index("--wait") + 1]) == 0.05
    # Another Run may already be using the Session. Only the requested Run is read.
    rpc.reply(
        "chat.run_result",
        {
            "run_id": RUN_ID,
            "found": True,
            "status": "completed",
            "content": "saved answer",
            "truncated": False,
            "timing": {"duration_ms": 12},
            "model": MODEL,
        },
    )
    for _ in range(2):
        code, out, _err = run_cli(*next_args)
        saved = json.loads(out)
        assert code == 0 and saved["status"] == "completed"
        assert saved["message"] == "saved answer" and saved["duration_ms"] == 12
        assert rpc.calls[-1][1] == {
            "agent_id": "coder@project",
            "session_id": "s-new",
            "run_id": RUN_ID,
            "include_live": True,
        }
    assert rpc.methods == ["chat.stream", "chat.run_result", "chat.run_result"]


@pytest.mark.parametrize("success", [True, False])
def test_session_wait_distinguishes_the_retry_model_from_earlier_output(
    rpc: FakeRpc,
    run_cli: RunCli,
    success: bool,
) -> None:
    fallback = "local/fallback"
    events = [
        *STARTED,
        answer(3, "Earlier output"),
        event(4, "model_fallback_activated", {"from_model": MODEL, "to_model": fallback}),
        event(5, "provider_request_status", {"state": "retrying", "model": fallback}),
    ]
    if success:
        events.extend(
            [
                event(6, "assistant_output", {"message": {"model": fallback, "content": "Done"}}),
                completed(7),
            ]
        )
    else:
        events.append(event(6, "run_failed", {"error": "unavailable"}))
    rpc.reply("chat.run_result", {"run_id": RUN_ID, "sse_url": SSE_URL, "events": events})
    args = ("session", "wait", "s-new", "--run", RUN_ID)
    code, out, err = run_cli(*args, "--output", "human")
    assert code == (0 if success else 1)
    assert fallback in err.splitlines()[1] and MODEL not in err.splitlines()[1]
    assert fallback in err and out.strip() == ("Done" if success else "Earlier output")
    code, out, _ = run_cli(*args, "--json")
    report = json.loads(out)
    assert report["model"] == (fallback if success else MODEL)
    assert report.get("request_model") == (None if success else fallback)


def test_session_wait_reports_current_state_without_sending_or_cancelling(
    rpc: FakeRpc,
    run_cli: RunCli,
    run_stream: FakeRunStream,
) -> None:
    args = ["session", "wait", "s-new", "--run", RUN_ID]
    live = {"run_id": RUN_ID, "sse_url": SSE_URL, "events": STARTED}
    rpc.reply("chat.run_result", {**live, "events": STARTED[1:]})
    terminal = completed(27)
    terminal["payload"]["run_usage"] = {"output_tokens": 1800}
    rpc.reply(
        "chat.run_result",
        {
            **live,
            "events": [terminal],
            "message": {"role": "assistant", "model": MODEL, "content": "x" * 7000},
        },
    )
    rpc.reply("chat.run_result", live)
    rpc.reply(
        "chat.run_result", {"run_id": RUN_ID, "found": True, "status": "failed", "content": ""}
    )
    code, out, err = run_cli(*args, "--wait", "0", "--output", "plain")
    assert code == 0 and "Not finished: Run run-1" in out and "Next: vbot session wait" in out
    assert float(out.split("--wait ")[1].split()[0]) == 0
    assert "Some Run events are missing" in err
    # A terminal snapshot wins even with no wait budget.
    code, out, _err = run_cli(*args, "--wait", "0", "--json")
    report = json.loads(out)
    assert code == 0 and report["message"] == "x" * 7000
    assert report["usage"] == {"output_tokens": 1800} and report["events_truncated"]
    run_stream.connection(interrupt=True)
    code, _out, _err = run_cli(*args)
    assert code == 130 and set(rpc.methods) == {"chat.run_result"}
    code, out, _err = run_cli(*args, "--json")
    saved = json.loads(out)
    assert code == 1 and saved["status"] == "failed" and saved["source"] == "history"
    assert "no failure details" in saved["error"]
    assert saved["next_command"].startswith("vbot session show s-new --agent main --run run-1 ")


@pytest.mark.parametrize("old_server", [True, False])
def test_session_wait_read_failure_offers_a_safe_command(
    old_server: bool, rpc: FakeRpc, run_cli: RunCli
) -> None:
    if old_server:
        rpc.fail(
            "chat.run_result", "invalid_request", "unsupported chat.run_result fields: include_live"
        )
    else:
        rpc.respond("chat.run_result", [])
    code, out, err = run_cli(
        "session", "wait", "s-existing", "--agent", "coder@project", "--run", RUN_ID, "--json"
    )
    report = json.loads(out)
    command = "show" if old_server else "wait"
    assert code == 1 and report["next_command"].startswith(
        f"vbot session {command} s-existing --agent coder@project --run run-1 "
    )
    assert ("Update the target server" if old_server else "Could not read Run") in report["error"]
    assert "--wait" not in report["next_command"].split()
    assert "may have taken effect" not in err and "Check the arguments" not in err
    assert rpc.methods == ["chat.run_result"]


@pytest.mark.parametrize("wait", [[], ["--wait", "0"]])
def test_chat_follows_only_the_returned_runs_own_stream(
    rpc: FakeRpc, run_stream: FakeRunStream, run_cli: RunCli, wait: list[str]
) -> None:
    rpc.reply(
        "chat.stream",
        {"session_id": "s-new", "run_id": RUN_ID, "sse_url": "/api/runs/run-2/events"},
    )
    code, out, _err = run_cli("chat", "--json", "Hello", *wait)
    report = json.loads(out)
    assert code == 1 and report["status"] == "unknown" and report["run_id"] == RUN_ID
    assert run_stream.queries == []


@pytest.mark.parametrize("outcome", ["completed", "handled", "new", "lost"])
@pytest.mark.parametrize("url", ["http://127.0.0.1:9123", "http://192.0.2.8:9123", "https://[::1]"])
def test_chat_followup_preserves_the_resolved_target(
    rpc: FakeRpc,
    run_stream: FakeRunStream,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
    url: str,
) -> None:
    target = resolve_instance(url=url, data_dir=tmp_path / "data with spaces")
    commands: list[tuple[str, ...]] = []
    format_command = chat_management.format_command

    def record_command(tokens: tuple[str, ...]) -> str:
        commands.append(tokens)
        return format_command(tokens)

    monkeypatch.setattr(chat_management, "format_command", record_command)
    if outcome in {"handled", "new"}:
        rpc.reply(
            "chat.stream",
            {
                "command_handled": True,
                "session_id": "s-new",
                "reply": "Moved",
                "data": (
                    {
                        "command": "new",
                        "navigation": {"kind": "new_session", "agent_id": "other@project"},
                    }
                    if outcome == "new"
                    else {"command": "switch", "agent_id": "other@project", "session_id": "s-other"}
                ),
            },
        )
    else:
        reply_run(rpc, "s-new")
        if outcome == "lost":
            run_stream.refuse(404)
        else:
            run_stream.connection(*TOOL_RUN)

    code = main.run(
        ["chat", "--agent", "builder@project", "Hello"], resolve=lambda **_options: target
    )
    _out, err = capsys.readouterr()

    assert code == (1 if outcome == "lost" else 0)
    assert len(commands) == 1
    assert format_command(commands[0]) in err
    followup = parse_args([*commands[0][1:], *([] if outcome == "lost" else ["Next message"])])
    assert followup.agent == (
        "other@project" if outcome in {"handled", "new"} else "builder@project"
    )
    assert followup.session == {"handled": "s-other", "new": None}.get(outcome, "s-new")
    if outcome == "lost":
        assert followup.command == "wait" and followup.run == RUN_ID
    monkeypatch.setenv("VBOT_SERVER_URL", "https://another.example")
    assert (
        resolve_instance(
            host=followup.host,
            port=followup.port,
            data_dir=followup.data_dir,
            url=selected_server_url(followup),
        )
        == target
    )


@pytest.mark.parametrize("prefix", ["", "[SI", "[SILENT]"])
def test_chat_ctrl_c_cancels_the_run_and_exits_130(
    rpc: FakeRpc,
    run_stream: FakeRunStream,
    run_cli: RunCli,
    prefix: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    reply_run(rpc, "s-new")
    rpc.reply("chat.cancel", {"run_id": RUN_ID, "status": "cancelled"})
    run_stream.connection(
        event(3, "provider_request_status", {"state": "waiting", "model": MODEL}),
        *([event(4, "assistant_output_delta", {"content_delta": prefix})] if prefix else []),
        interrupt=True,
    )

    code, out, err = run_cli("chat", "Hello")

    assert code == 130
    assert out == ("[SI\n" if prefix == "[SI" else "")
    assert rpc.params("chat.cancel") == {"run_id": RUN_ID, "reason": "user"}
    assert f"requested cancellation of Run {RUN_ID}" in err

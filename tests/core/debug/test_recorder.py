"""Tests for ProviderDebugRecorder / _TraceCapture: shape, redaction, lifecycle.

These drive the capture object directly (as the HTTP transport does) without a
real network, asserting the canonical trace shape in ``.vorch/domain-maps/debug.md``:
one complete raw request and one complete raw response per provider call, with
the full aggregate body (streaming or not) under ``response.body`` and no
``stream.events`` split.
"""

from __future__ import annotations

import gzip
import threading
from compression import zstd
from pathlib import Path
from typing import override
from urllib.parse import unquote

import httpx
import pytest

from core.debug import recorder as recorder_module
from core.debug import store as store_module
from core.debug.recorder import DebugContext, ProviderDebugRecorder
from core.debug.store import DebugTraceStore, drain_debug_traces

_REDACTED = "[REDACTED]"


@pytest.fixture
def store(tmp_path: Path) -> DebugTraceStore:
    return DebugTraceStore(tmp_path, trace_limit=50)


@pytest.fixture
def recorder(store: DebugTraceStore) -> ProviderDebugRecorder:
    return ProviderDebugRecorder(store)


def _make_context(**overrides) -> DebugContext:
    defaults: dict = {
        "run_id": "run-1",
        "agent_id": "agent-1",
        "session_id": "session-1",
        "provider_id": "openai",
        "connection_id": "conn-1",
        "model_id": "gpt-4",
        "streaming": False,
        "iteration_number": 1,
    }
    defaults.update(overrides)
    return DebugContext(**defaults)


def _latest_trace(store: DebugTraceStore) -> dict:
    traces = store.get_traces()
    assert traces, "expected at least one trace in store"
    return store.get_trace(traces[0]["trace_id"])


class TestFullCycle:
    def test_streaming_cycle_produces_one_complete_raw_trace(self, recorder, store):
        recorder.set_context(_make_context(streaming=True))
        assert store.get_traces() == []
        capture = recorder.begin_capture(
            method="POST",
            url="https://api.example.com/v1/chat",
            headers={"Content-Type": "application/json", "X-Location": "Zürich"},
            body=b'{"model":"gpt-4"}',
        )
        capture.record_response_head(
            429, {"Content-Type": "application/json", "X-Location": "Zürich"}
        )
        capture.feed_body(b'data: {"delta":"hi"}\n\n')
        capture.feed_body(b"data: [DONE]\n\n")
        capture.finalize()

        trace = _latest_trace(store)
        assert trace["trace_id"]
        assert trace["type"] == "provider_request"
        assert "timestamp" in trace
        assert trace["provider_id"] == "openai"
        assert trace["model_id"] == "gpt-4"
        assert trace["context"]["run_id"] == "run-1"
        assert trace["context"]["connection_id"] == "conn-1"
        assert trace["context"]["iteration_number"] == 1
        assert trace["context"]["streaming"] is True
        assert trace["request"]["method"] == "POST"
        assert trace["request"]["body"] == '{"model":"gpt-4"}'
        assert trace["request"]["headers"]["X-Location"] == "Zürich"
        assert trace["response"]["headers"]["X-Location"] == "Zürich"
        assert trace["response"]["status_code"] == 429
        # Streamed or not, success or error: the whole raw body in one response.
        assert trace["response"]["body"] == 'data: {"delta":"hi"}\n\ndata: [DONE]\n\n'
        assert "stream" not in trace
        assert isinstance(trace["duration_ms"], int)

    @pytest.mark.parametrize("content_encoding", ["gzip", "x-unsupported", "inconnu-été"])
    def test_undecodable_content_encoding_keeps_the_received_body(
        self, recorder, store, content_encoding
    ):
        capture = recorder.begin_capture(
            method="POST", url="https://api.example.com/v1/chat", headers={}, body=None
        )
        capture.record_response_head(502, {"Content-Encoding": content_encoding})
        capture.feed_body(b"upstream failed")
        capture.finalize()

        assert _latest_trace(store)["response"]["body"] == "upstream failed"

    @pytest.mark.parametrize(
        ("encoding", "body", "recorded"),
        [
            pytest.param(
                "zstd", zstd.compress(b'{"model":"gpt-5"}'), '{"model":"gpt-5"}', id="zstd"
            ),
            pytest.param(
                "gzip", gzip.compress(b'{"model":"gpt-5"}'), '{"model":"gpt-5"}', id="gzip"
            ),
            pytest.param("zstd", b"not zstd", "not zstd", id="invalid-zstd"),
            pytest.param("gzip", b"not gzip", "not gzip", id="invalid-gzip"),
        ],
    )
    def test_a_compressed_request_body_is_recorded_as_the_payload_sent(
        self, recorder, store, encoding, body, recorded
    ):
        capture = recorder.begin_capture(
            method="POST",
            url="https://api.example.com/v1/responses",
            headers={"Content-Encoding": encoding},
            body=body,
        )
        capture.finalize()

        trace = _latest_trace(store)["request"]
        assert trace["body"] == recorded
        assert trace["headers"]["Content-Encoding"] == encoding

    @pytest.mark.parametrize(
        ("limit", "request_body", "response", "expected_request", "expected_response"),
        [
            # A cut wire body is kept as received. Decoding it would fail.
            (
                4,
                b"prompt",
                b"abcdefgh",
                "prom\n[2 more bytes not recorded]",
                "abcd\n[4 more bytes not recorded]",
            ),
            # Complete compressed bodies can expand beyond the limit.
            (
                64,
                b"p" * 100,
                gzip.compress(b"r" * 200),
                "p" * 64 + "\n[36 more bytes not recorded]",
                "r" * 64 + "\n[136 more bytes not recorded]",
            ),
        ],
        ids=["wire-prefix", "decoded-prefix"],
    )
    def test_body_limit_keeps_the_start_of_each_body_and_counts_the_rest(
        self, store, limit, request_body, response, expected_request, expected_response
    ):
        recorder = ProviderDebugRecorder(store, body_limit=limit)
        capture = recorder.begin_capture(
            method="POST",
            url="https://api.example.com/v1/images",
            headers={"Content-Encoding": "gzip"},
            body=gzip.compress(request_body),
        )
        capture.record_response_head(200, {"Content-Encoding": "gzip"})
        capture.feed_body(response[:3])
        capture.feed_body(response[3:])
        capture.finalize()

        trace = _latest_trace(store)
        assert trace["request"]["body"] == expected_request
        assert trace["response"]["body"] == expected_response


class TestRedaction:
    def test_headers_and_url_are_redacted_but_bodies_are_stored_raw(self, recorder, store):
        recorder.set_context(_make_context(connection_id="openai:subscription:private_account"))
        capture = recorder.begin_capture(
            method="POST",
            url="https://api.example.com/v1/models?token=secret123&limit=10",
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer sk-abc",
                "chatgpt-account-id": "acct-123",
                "cookie": "session=abc",
            },
            body=b'{"api_key":"sk-secret","model":"gpt-4"}',
        )
        capture.record_response_head(
            200,
            {
                "openai-organization": "org-123",
                "set-cookie": "session=def",
                "X-Refresh-Token": "leak",
                "x-request-id": "r1",
            },
        )
        capture.feed_body(b'{"token":"raw"}')
        capture.finalize()

        trace = _latest_trace(store)
        assert trace["context"]["connection_id"] == "openai:subscription"
        assert trace["request"]["headers"] == {
            "Content-Type": "application/json",
            "Authorization": _REDACTED,
            "chatgpt-account-id": _REDACTED,
            "cookie": _REDACTED,
        }
        stored_url = trace["request"]["url"]
        assert "secret123" not in stored_url
        assert "limit=10" in stored_url
        assert _REDACTED in unquote(stored_url)
        assert trace["response"]["headers"] == {
            "openai-organization": _REDACTED,
            "set-cookie": _REDACTED,
            "X-Refresh-Token": _REDACTED,
            "x-request-id": "r1",
        }
        # Prompt and payload content is never redacted.
        assert trace["request"]["body"] == '{"api_key":"sk-secret","model":"gpt-4"}'
        assert trace["response"]["body"] == '{"token":"raw"}'


class _UnprintableError(Exception):
    @override
    def __str__(self) -> str:
        raise ValueError("could not format the error")


class TestErrorCapture:
    @pytest.mark.parametrize(
        ("failure", "message"),
        [
            (ValueError("test error message"), "test error message"),
            (_UnprintableError(), _REDACTED),
            (httpx.LocalProtocolError("Illegal header value b'Bearer secret '"), _REDACTED),
            (httpx.RemoteProtocolError("illegal header line: b'Set-Cookie: secret'"), _REDACTED),
        ],
    )
    def test_records_error_type_and_message(self, recorder, store, failure, message):
        recorder.set_context(_make_context())
        capture = recorder.begin_capture(
            method="POST", url="https://api.example.com/v1/chat", headers={}, body=None
        )
        capture.record_error(failure)
        capture.finalize()

        error = _latest_trace(store)["error"]
        assert error["type"] == type(failure).__name__
        assert error["message"] == message


class TestLifecycle:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("body", [None, b"", b' {"text": "\xc3\xa4\xff"} \n'])
    async def test_request_body_decoding_runs_only_on_the_trace_thread(
        self, recorder, store, monkeypatch, body
    ):
        event_loop_thread = threading.get_ident()
        decode_threads = []
        decode_body = recorder_module._decode_body

        def tracked_decode(raw):
            decode_threads.append(threading.get_ident())
            return decode_body(raw)

        monkeypatch.setattr(recorder_module, "_decode_body", tracked_decode)
        capture = recorder.begin_capture(
            method="POST", url="https://api.example.com/v1/chat", headers={}, body=body
        )
        assert decode_threads == []

        capture.finalize()
        await drain_debug_traces()

        entries = await store.get_traces_async()
        assert len(entries) == 1
        trace = await store.get_trace_async(entries[0]["trace_id"])
        assert trace["request"]["body"] == (body.decode("utf-8", "replace") if body else None)
        assert decode_threads
        assert event_loop_thread not in decode_threads

    @pytest.mark.asyncio
    async def test_overlapping_captures_keep_independent_request_snapshots(self, recorder, store):
        captures = []
        headers = {"X-Request-Id": "", "Authorization": "Bearer secret"}
        for index in range(10):
            request_id = f"request-{index}"
            recorder.set_context(_make_context(run_id=request_id))
            headers["X-Request-Id"] = request_id
            capture = recorder.begin_capture(
                method="POST",
                url="https://api.example.com/v1/chat",
                headers=headers,
                body=f' {{"text": "{request_id} ä"}} \n'.encode(),
            )
            capture.record_response_head(200, {})
            capture.feed_body(request_id.encode())
            captures.append(capture)

        # Later header or context changes never alter a capture that already began.
        headers["X-Request-Id"] = "changed-after-capture"
        recorder.set_context(_make_context(run_id="changed-after-capture"))
        for capture in reversed(captures):
            capture.finalize()
        await drain_debug_traces()

        entries = await store.get_traces_async()
        assert len(entries) == len(captures)
        for entry in entries:
            trace = await store.get_trace_async(entry["trace_id"])
            request_id = trace["context"]["run_id"]
            assert trace["request"]["body"] == f' {{"text": "{request_id} ä"}} \n'
            assert trace["request"]["headers"] == {
                "X-Request-Id": request_id,
                "Authorization": _REDACTED,
            }
            assert trace["response"]["body"] == request_id

    def test_a_slow_request_marks_every_capture_of_its_own_context(self, recorder, store):
        for iteration in (1, 2, 2):
            recorder.set_context(_make_context(iteration_number=iteration))
            recorder.begin_capture(
                method="POST", url="https://api.example.com/v1/chat", headers={}, body=None
            ).finalize()

        kept = recorder.keep_slow(_make_context(iteration_number=2), 31_000)

        assert len(kept) == 2
        assert {t["trace_id"] for t in store.get_traces() if t["slow_ms"] == 31_000} == set(kept)
        assert recorder.keep_slow(_make_context(run_id="other"), 31_000) == []

    def test_double_finalize_writes_once(self, recorder, store):
        recorder.set_context(_make_context())
        capture = recorder.begin_capture(
            method="POST", url="https://api.example.com/v1/chat", headers={}, body=None
        )
        capture.record_response_head(200, {})
        capture.finalize()
        capture.finalize()

        assert len(store.get_traces()) == 1

    def test_finalize_returns_before_the_durable_write(self, recorder, store, monkeypatch):
        """The Provider call hands the capture off; it never waits for the durable write."""
        entered = threading.Event()
        release = threading.Event()
        write = store_module.atomic_write_text

        def slow_write(path, text, **options):
            entered.set()
            release.wait(timeout=5)
            write(path, text, **options)

        monkeypatch.setattr(store_module, "atomic_write_text", slow_write)
        recorder.set_context(_make_context())
        capture = recorder.begin_capture(
            method="POST", url="https://api.example.com/v1/chat", headers={}, body=b"{}"
        )
        capture.record_response_head(200, {})
        capture.feed_body(b"first")
        try:
            capture.finalize()
            assert entered.wait(timeout=5)
            assert not release.is_set()
            # Bytes arriving after finalize never change the handed-off trace.
            capture.feed_body(b"late")
        finally:
            release.set()

        trace = _latest_trace(store)
        assert trace["response"]["body"] == "first"

    def test_full_backlog_drops_the_trace_with_a_warning(
        self, recorder, store, monkeypatch, caplog
    ):
        monkeypatch.setattr(store, "save_trace_in_background", lambda *_args: False)
        caplog.set_level("WARNING", logger="vbot.debug")
        recorder.set_context(_make_context())
        capture = recorder.begin_capture(
            method="POST", url="https://api.example.com/v1/chat", headers={}, body=None
        )

        capture.finalize()

        assert store.get_traces() == []
        assert [record.name for record in caplog.records] == ["vbot.debug"]

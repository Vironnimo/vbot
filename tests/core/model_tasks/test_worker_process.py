"""JSON-line framing shared by local Model workers."""

import io
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.model_tasks import _worker_process


@pytest.mark.parametrize("delimiter", [(b"\n",), (b"\r", b"\n")], ids=["lf", "split-crlf"])
def test_reply_limit_counts_json_bytes(
    monkeypatch: pytest.MonkeyPatch, delimiter: tuple[bytes, ...]
) -> None:
    reply = b'{"ok":true}'
    stdout = Mock()
    stdout.read.side_effect = [reply, *delimiter, reply + b" \n"]
    process = SimpleNamespace(stdin=io.BytesIO(), stdout=stdout, poll=lambda: 0)
    monkeypatch.setattr(_worker_process.subprocess, "Popen", Mock(return_value=process))
    monkeypatch.setattr(_worker_process.JsonLineWorker, "_make_nonblocking", lambda _: None)
    worker = _worker_process.JsonLineWorker(Path("worker"), Path("fixture"), [])
    try:
        with closing(worker.exchange({}, 30, read_limit=len(reply))) as frames:
            assert next(frames) == {"ok": True}
            with pytest.raises(ValueError):
                next(frames)
    finally:
        worker.close()

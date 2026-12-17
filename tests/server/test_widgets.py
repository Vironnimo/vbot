"""Agent widgets end to end: shown by show_widget, served by capability, values sent back."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient  # type: ignore[import-not-found]

from core.tools.show_widget import register_show_widget_tool
from server.app import create_app
from server.widget_document import _escape_library, widget_document
from tests.server.rpc_test_support import StubAdapter, StubRuntime

_CODE = '<input type="range" name="line_height" min="1" max="2" step="0.1" value="1.4">'


def _rpc(client: TestClient, method: str, **params: Any) -> dict[str, Any]:
    return cast(
        dict[str, Any], client.post("/api/rpc", json={"method": method, "params": params}).json()
    )


def _widgets(value: Any) -> Iterator[dict[str, Any]]:
    """Every projected ``widget`` reference inside a History payload."""
    if isinstance(value, dict):
        widget = value.get("widget")
        if isinstance(widget, dict) and "url" in widget:
            yield widget
        for item in value.values():
            yield from _widgets(item)
    elif isinstance(value, list):
        for item in value:
            yield from _widgets(item)


def test_a_shown_widget_is_served_and_its_values_reach_the_agent_with_the_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    adapter = StubAdapter(
        [
            {
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_widget",
                        "name": "show_widget",
                        "arguments": {"title": "Text spacing", "widget_code": _CODE},
                    }
                ],
            },
            {"content": "Adjust the slider.", "tool_calls": None},
            {"content": "Applied 1.6.", "tool_calls": None},
        ]
    )
    runtime = StubRuntime(tmp_path, adapter)
    register_show_widget_tool(runtime.tools)
    app = create_app(runtime=cast(Any, runtime))
    session = {"agent_id": "coder", "session_id": "session-one"}

    with TestClient(app) as client:
        _rpc(client, "session.create", **session)
        _rpc(client, "chat.send", **session, content="Let me tune the spacing")
        [widget] = list(_widgets(_rpc(client, "chat.history", **session)["result"]))
        served = client.get(widget["url"], headers={"Accept-Encoding": "gzip"})
        original = client.get(widget["url"], headers={"Accept-Encoding": "identity"})
        forged = client.get(widget["url"][:-4] + "AAAA")
        values = [{"widget_id": widget["id"], "state": {"line_height": 1.6}}]
        new_session = _rpc(
            client,
            "chat.send",
            agent_id="coder",
            new_session={},
            content="Take it",
            widget_states=values,
        )
        # A widget the conversation no longer shows, such as after an edit, is dropped.
        gone = {"widget_id": "res_unknown", "state": {"line_height": 9}}
        sent = _rpc(
            client,
            "chat.send",
            **session,
            content="Take it like this",
            widget_states=[gone, *values],
        )
        history = _rpc(client, "chat.history", **session)["result"]

    assert widget["title"] == "Text spacing"
    assert served.status_code == 200
    assert served.content == original.content
    assert served.headers["content-encoding"] == "gzip"
    assert served.headers["vary"] == original.headers["vary"] == "Accept-Encoding"
    document = served.text
    assert _CODE in document and "vbot-widget-hello" in document
    policy = served.headers["content-security-policy"]
    assert policy == original.headers["content-security-policy"]
    assert "sandbox allow-scripts;" in policy and "allow-downloads" not in policy
    assert "frame-ancestors 'self'" in policy
    # Libraries load from the local build and the allowlisted CDNs only; data
    # connections reach no other origin, images any HTTPS origin.
    assert "/assets/widgets/" in policy and "script-src https:" not in policy
    assert "https://cdn.jsdelivr.net" in policy and "https://fonts.gstatic.com" in policy
    assert "connect-src https://cdnjs.cloudflare.com" in policy
    assert "img-src https: " in policy
    assert "font-src data: http" in policy and "/assets/widgets/ https://cdnjs" in policy
    assert served.headers["cache-control"] == "no-store"
    assert forged.status_code == 404
    # A new Session shows no widget, so the send is refused before anything is stored.
    assert new_session["ok"] is False
    assert new_session["error"]["code"] == "invalid_request"
    assert sent["ok"] is True
    # The Model reads the values as quoted data right before the user's words.
    request = json.dumps(adapter.requests[-1]["messages"], ensure_ascii=False)
    values_at = request.index('\\"Text spacing\\": {\\"line_height\\": 1.6}')
    assert values_at < request.index("Take it like this")
    # The user sees what was sent as its own row, ahead of the message it came with.
    rows = [message for message in history["messages"] if message["role"] != "run_summary"]
    assert [row["role"] for row in rows[-3:]] == ["widget_state", "user", "assistant"]
    assert rows[-3]["widgets"] == [
        {"widget_id": widget["id"], "title": "Text spacing", "state": {"line_height": 1.6}}
    ]
    assert [m["content"] for m in history["messages"] if m["role"] == "user"] == [
        "Let me tune the spacing",
        "Take it like this",
    ]


@pytest.mark.parametrize(
    ("code", "shell_after"),
    [
        ('﻿<!DOCTYPE html>\n<!-- v2 -->\n<html lang="de">\n<head>', "<head>"),
        ("<html><body>No head</body></html>", "<html>"),
        ("""<html title="a > b"><head data-x='1 > 0'>""", "<head data-x='1 > 0'>"),
        ('<p>x</p><script>const page = "<html><head>";</script>', None),
        ("<!-- <head> --><p>x</p>", None),
        ("<!-- top --><div>x</div><!-- more --><html><head>", None),
    ],
    ids=[
        "document",
        "document-without-head",
        "quoted-tags",
        "html-in-script",
        "head-in-comment",
        "separate-comments",
    ],
)
def test_only_a_leading_html_tag_makes_a_whole_document(code: str, shell_after: str | None) -> None:
    document = widget_document("Plan", code).decode()
    shell = document.index("<script>")
    if shell_after is None:
        # A fragment goes into a new document's body, after the shell.
        assert document.startswith('<!doctype html><html lang="en">')
        assert shell < document.index(code)
    else:
        # The Agent's document gets the shell right after its own opening tags.
        prefix = code[: code.index(shell_after) + len(shell_after)]
        assert document.startswith(prefix + "<style>")
        assert document.endswith(code[len(prefix) :])
        assert shell > len(prefix)


def test_inline_widget_library_reuses_escaped_source_until_its_file_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assets = tmp_path / "assets/widgets"
    assets.mkdir(parents=True)
    mermaid = assets / "mermaid-a1b2c3d4.js"
    original = "const text = 'α</ScRiPt>';"
    updated = original.replace("α", "β")
    mermaid.write_text(original, encoding="utf-8")
    before = mermaid.stat()
    replacement = assets / "replacement"
    replacement.write_text(updated, encoding="utf-8")
    os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
    (tmp_path / "widget-libraries.json").write_text(
        json.dumps({"chart": "chart-a1b2c3d4.js", "mermaid": mermaid.name}), encoding="utf-8"
    )
    (assets / "chart-a1b2c3d4.js").write_text("const chart = 1;", encoding="utf-8")
    monkeypatch.setattr("server.widget_document._WEBUI_DIST", tmp_path)
    encoded = []

    def observe_escape(source: bytes) -> str:
        encoded.append(source)
        return _escape_library(source)

    monkeypatch.setattr("server.widget_document._escape_library", observe_escape)

    def embedded() -> dict[str, str]:
        document = widget_document(
            "Diagram",
            '<pre class="mermaid">graph TD;</pre>',
            components=True,
            inline_libraries=True,
        ).decode()
        data = document.split('id="vbot-local-libraries">', 1)[1].split("</script>", 1)[0]
        assert "<" not in data
        return cast(dict[str, str], json.loads(data))

    assert embedded() == embedded() == {"mermaid": original}
    assert encoded == [original.encode()]
    replacement.replace(mermaid)
    after = mermaid.stat()
    assert (after.st_mtime_ns, after.st_size) == (before.st_mtime_ns, before.st_size)
    assert embedded() == {"mermaid": updated}
    mermaid.write_bytes(original.encode())
    os.utime(mermaid, ns=(after.st_atime_ns, after.st_mtime_ns))
    assert embedded() == {"mermaid": original}
    assert encoded == [original.encode(), updated.encode(), original.encode()]
    mermaid.unlink()
    assert embedded() == {}

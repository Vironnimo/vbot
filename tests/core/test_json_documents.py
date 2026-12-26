"""The durable JSON document contract: shapes, unknown fields, versions and safe writes."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from core.config_validation import JsonDiagnostic, add_error, decode_json_document
from core.database import older_format_hint
from core.database.config_backups import configuration_paths
from core.json_documents import (
    DOCUMENTS_OUTSIDE_SNAPSHOTS,
    DURABLE_DOCUMENTS,
    FORMAT_VERSION_FIELD,
    OPAQUE,
    SNAPSHOT_DOCUMENTS,
    JsonDocumentFormat,
    JsonDocumentWriteError,
    documents_written,
    is_snapshot_document_path,
    json_document,
    json_list,
    json_map,
    json_object,
    preserve_unknown_fields,
    render_json_document,
    snapshot_document_paths,
    strip_unknown_fields,
    validate_collection_root,
    validate_format_version,
    warn_unknown_fields,
    write_json_document,
)

ENTRY = json_object({"id", "name", "options"}, {"options": json_object({"level"})})
SHAPE = json_document(
    {"title", "entries", "tools", "blob"},
    {
        "entries": json_list(ENTRY, key="id"),
        "tools": json_map(json_object({"enabled"}), known={"bash": json_object({"env"})}),
        "blob": OPAQUE,
    },
)


def _validate(data: Any) -> list[JsonDiagnostic]:
    diagnostics: list[JsonDiagnostic] = []
    if not isinstance(data, dict):
        add_error(diagnostics, "$", "must be an object")
        return diagnostics
    if not validate_format_version(diagnostics, data, 1):
        return diagnostics
    if "title" in data and not isinstance(data["title"], str):
        add_error(diagnostics, "$.title", "must be a string")
    return diagnostics


FORMAT = JsonDocumentFormat(name="test document", version=1, shape=SHAPE, validate=_validate)


def _read(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def test_strip_unknown_fields_keeps_only_modeled_fields_at_every_level() -> None:
    raw = {
        "format_version": 1,
        "title": "t",
        "future": 1,
        "entries": [{"id": "a", "name": "A", "extra": True, "options": {"level": 1, "x": 2}}],
        "tools": {"bash": {"env": [], "shell": "zsh"}, "other": {"enabled": True, "y": 1}},
        "blob": {"anything": {"goes": 1}},
    }

    stripped = strip_unknown_fields(raw, SHAPE)

    assert stripped == {
        "format_version": 1,
        "title": "t",
        "entries": [{"id": "a", "name": "A", "options": {"level": 1}}],
        "tools": {"bash": {"env": []}, "other": {"enabled": True}},
        "blob": {"anything": {"goes": 1}},
    }
    stripped["blob"]["anything"]["goes"] = 2
    assert raw["blob"] == {"anything": {"goes": 1}}


@pytest.mark.parametrize(
    ("previous", "current", "expected"),
    [
        pytest.param(
            {
                "title": "old",
                "future": {"keep": True},
                "entries": [
                    {"id": "a", "name": "A", "extra": 1, "options": {"level": 1, "x": 2}},
                    {"id": "gone", "name": "G", "extra": 2},
                ],
                "tools": {"bash": {"env": [], "shell": "zsh"}, "other": {"enabled": True, "y": 1}},
                "blob": {"old": True},
            },
            {
                "title": "new",
                "entries": [
                    {"id": "a", "name": "A2", "options": {"level": 3}},
                    {"id": "b", "name": "B"},
                ],
                "tools": {"bash": {"env": ["X"]}},
                "blob": {"new": True},
            },
            {
                "title": "new",
                "entries": [
                    {"id": "a", "name": "A2", "options": {"level": 3, "x": 2}, "extra": 1},
                    {"id": "b", "name": "B"},
                ],
                "tools": {"bash": {"env": ["X"], "shell": "zsh"}},
                "blob": {"new": True},
                "future": {"keep": True},
            },
            id="restored-where-the-object-remains",
        ),
        pytest.param(
            {"future": "old"}, {"future": "owner"}, {"future": "owner"}, id="current-wins"
        ),
        pytest.param(
            {"entries": [{"id": "a", "extra": 1}, {"id": "a", "extra": 2}]},
            {"entries": [{"id": "a", "name": "A"}]},
            {"entries": [{"id": "a", "name": "A"}]},
            id="ambiguous-identity-skipped",
        ),
        pytest.param(
            {"entries": [{"id": "a", "extra": 1}]},
            {"entries": [{"id": "a", "name": "A"}, {"id": "a", "name": "B"}]},
            {"entries": [{"id": "a", "name": "A"}, {"id": "a", "name": "B"}]},
            id="ambiguous-destination-skipped",
        ),
    ],
)
def test_preserve_unknown_fields(
    previous: dict[str, Any], current: dict[str, Any], expected: dict[str, Any]
) -> None:
    assert preserve_unknown_fields(previous, current, SHAPE) == expected


def test_warn_unknown_fields_reports_every_modeled_level() -> None:
    diagnostics: list[JsonDiagnostic] = []
    raw = {
        "format_version": 1,
        "future": 1,
        "entries": [{"id": "a", "extra": True, "options": {"x": 2}}],
        "tools": {"bash": {"shell": "zsh"}},
        "blob": {"anything": 1},
    }

    warn_unknown_fields(diagnostics, "$", raw, SHAPE, label="test field")

    assert [(d.severity, d.path, d.message) for d in diagnostics] == [
        ("warning", "$.future", "unknown test field: future"),
        ("warning", "$.entries[0].extra", "unknown test field: extra"),
        ("warning", "$.entries[0].options.x", "unknown test field: x"),
        ("warning", "$.tools.bash.shell", "unknown test field: shell"),
    ]


def test_json_object_rejects_nested_shapes_for_undeclared_fields() -> None:
    with pytest.raises(ValueError, match="undeclared fields: other"):
        json_object({"a"}, {"other": OPAQUE})


@pytest.mark.parametrize(
    ("data", "supported", "fragments"),
    [
        ({}, 1, ("is required", older_format_hint())),
        ({"format_version": True}, 1, ("must be a positive integer",)),
        ({"format_version": "1"}, 1, ("must be a positive integer",)),
        ({"format_version": 0}, 1, ("must be a positive integer",)),
        ({"format_version": 2}, 1, ("written by a newer vBot and is left unchanged",)),
        ({"format_version": 1}, 2, ("convert the file first",)),
        ({"format_version": 1}, 1, None),
    ],
)
def test_validate_format_version_accepts_only_the_supported_version(
    data: dict[str, Any], supported: int, fragments: tuple[str, ...] | None
) -> None:
    diagnostics: list[JsonDiagnostic] = []

    assert validate_format_version(diagnostics, data, supported) is (fragments is None)
    if fragments is None:
        assert diagnostics == []
    else:
        assert [diagnostic.path for diagnostic in diagnostics] == ["$.format_version"]
        assert all(fragment in diagnostics[0].message for fragment in fragments)


def test_only_the_document_root_owns_the_format_version() -> None:
    data = decode_json_document(
        '{"format_version":1,"future":{"format_version":2,"format_version":3},"name":1,"name":2}'
    )
    assert data == {"format_version": 1, "future": {"format_version": 3}, "name": 2}


@pytest.mark.parametrize(
    ("data", "path", "message"),
    [
        ([], "$", "Expected a JSON object, got list"),
        ({"entries": []}, "$.format_version", "is required"),
        ({"format_version": 1}, "$.entries", "is required"),
        ({"format_version": 1, "entries": {}}, "$.entries", "must be an array"),
    ],
)
def test_validate_collection_root_rejects_an_unreadable_root(
    data: Any, path: str, message: str
) -> None:
    diagnostics: list[JsonDiagnostic] = []

    assert (
        validate_collection_root(diagnostics, data, version=1, shape=SHAPE, collection="entries")
        is None
    )
    assert [(item.severity, item.path) for item in diagnostics] == [("error", path)]
    assert diagnostics[0].message.startswith(message)


def test_validate_collection_root_returns_the_entries_and_warns_on_unknown_fields() -> None:
    diagnostics: list[JsonDiagnostic] = []
    data = {"format_version": 1, "future": 1, "entries": [{"id": "a"}, "broken"]}

    entries = validate_collection_root(
        diagnostics, data, version=1, shape=SHAPE, collection="entries"
    )

    assert entries == [{"id": "a"}, "broken"]
    assert [(item.severity, item.path) for item in diagnostics] == [("warning", "$.future")]


def test_write_json_document_creates_a_versioned_document(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "doc.json"

    write_json_document(path, {"title": "ünï", "format_version": 99}, FORMAT)

    text = path.read_text(encoding="utf-8")
    assert text == '{\n  "format_version": 1,\n  "title": "ünï"\n}\n'


def test_write_json_document_round_trips_unknown_fields(tmp_path: Path) -> None:
    path = tmp_path / "doc.json"
    future = [1, 2, {"escaped": "\udcff", "literal": "\\udcff", "name": "ünï"}]
    path.write_text(
        json.dumps(
            {
                "format_version": 1,
                "title": "old",
                "future": future,
                "entries": [{"id": "a", "name": "A", "extra": {"deep": 1}}],
            }
        ),
        encoding="utf-8",
    )
    loaded = strip_unknown_fields(_read(path), SHAPE)
    loaded["title"] = "new"

    original = path.read_bytes()
    changes = documents_written()
    preview = write_json_document(path, loaded, FORMAT, operation="preview")
    assert path.read_bytes() == original
    assert documents_written() == changes

    committed = write_json_document(path, loaded, FORMAT)

    assert preview == committed == path.read_text(encoding="utf-8")
    assert "ünï" in committed
    assert _read(path) == {
        "format_version": 1,
        "title": "new",
        "entries": [{"id": "a", "name": "A", "extra": {"deep": 1}}],
        "future": future,
    }


def test_write_json_document_preserves_deep_unknown_data(tmp_path: Path) -> None:
    path = tmp_path / "doc.json"
    nested = "[" * 550 + "0" + "]" * 550
    path.write_text('{"format_version":1,"future":' + nested + "}", encoding="utf-8")
    write_json_document(path, {"title": "changed"}, FORMAT)
    assert json.dumps(_read(path)["future"]) == nested


def test_write_json_document_never_emits_an_overflowing_number(tmp_path: Path) -> None:
    path = tmp_path / "doc.json"
    original = '{"format_version":1,"future":1e500}'
    path.write_text(original, encoding="utf-8")
    with pytest.raises(JsonDocumentWriteError) as error:
        write_json_document(path, {"title": "changed"}, FORMAT)
    assert error.value.diagnostics[0].code == "invalid_json"
    assert path.read_text(encoding="utf-8") == original


def test_write_json_document_keeps_unmodeled_map_entries_of_drop_empty_maps(
    tmp_path: Path,
) -> None:
    shape = json_document(
        {"overrides"}, {"overrides": json_map(json_object({"model"}), drop_empty=True)}
    )
    fmt = JsonDocumentFormat(name="test document", version=1, shape=shape, validate=_validate)
    path = tmp_path / "doc.json"
    path.write_text(
        json.dumps(
            {
                "format_version": 1,
                "overrides": {
                    "future_only": {"future": 1},
                    "cleared": {"model": "a"},
                    "mixed": {"model": "b", "future": 2},
                },
            }
        ),
        encoding="utf-8",
    )
    loaded = strip_unknown_fields(_read(path), shape)
    assert loaded["overrides"]["future_only"] == {}
    loaded["overrides"]["cleared"] = {}
    loaded["overrides"]["mixed"] = {}
    loaded["overrides"]["new"] = {}

    write_json_document(path, loaded, fmt)

    # An entry disappears only once it holds no field at all, known or unknown.
    assert _read(path)["overrides"] == {"future_only": {"future": 1}, "mixed": {"future": 2}}


@pytest.mark.parametrize(
    ("content", "unreadable"),
    [
        ("{not json", False),
        (r'{"format_version":2,"format\u005fversion":1}', False),
        (r'{"format_version":1,"title":"ok","future":[{"x":1,"\u0078":2}]}', False),
        pytest.param("[" * 100_000 + "0" + "]" * 100_000, False, id="decoder-nesting-limit"),
        (json.dumps({"title": "missing version"}), False),
        (json.dumps({"format_version": 2, "title": "newer"}), False),
        (json.dumps({"format_version": 1, "title": 5}), False),
        # A file whose folder denies access is not missing, however Path.exists answers.
        (json.dumps({"format_version": 1, "title": "kept"}), True),
    ],
)
def test_write_json_document_never_overwrites_a_file_that_failed_to_load(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deny_access: Callable[[Path], None],
    content: str,
    unreadable: bool,
) -> None:
    path = tmp_path / "locked" / "doc.json"
    path.parent.mkdir()
    path.write_text(content, encoding="utf-8")
    if unreadable:
        deny_access(path.parent)

    with pytest.raises(JsonDocumentWriteError, match="Refusing to overwrite test document"):
        write_json_document(path, {"title": "new"}, FORMAT)

    monkeypatch.undo()
    assert path.read_text(encoding="utf-8") == content


def test_write_json_document_reset_replaces_a_file_that_failed_to_load(tmp_path: Path) -> None:
    path = tmp_path / "doc.json"
    path.write_text(json.dumps({"format_version": 2, "future": 1}), encoding="utf-8")

    write_json_document(path, {"title": "reset"}, FORMAT, reset=True)

    assert _read(path) == {"format_version": 1, "title": "reset"}


def test_render_json_document_sorts_nested_keys_after_the_version() -> None:
    text = render_json_document(
        {"b": {"z": 1, "a": [{"y": 1, "x": 2}]}, "a": 1}, version=1, sort_keys=True
    )

    assert list(json.loads(text)) == [FORMAT_VERSION_FIELD, "a", "b"]
    assert text.index('"x"') < text.index('"y"')
    assert text.index('"a": [') < text.index('"z"')


def test_snapshot_documents_leave_out_blob_sidecars_access_and_setup(
    tmp_path: Path,
) -> None:
    assert set(DURABLE_DOCUMENTS) >= DOCUMENTS_OUTSIDE_SNAPSHOTS
    assert set(SNAPSHOT_DOCUMENTS) == (set(DURABLE_DOCUMENTS) - DOCUMENTS_OUTSIDE_SNAPSHOTS) | {
        "direct_inputs",
        "bootstrap_jobs",
    }
    assert {DURABLE_DOCUMENTS[kind] for kind in DOCUMENTS_OUTSIDE_SNAPSHOTS} == {
        "artifacts/attachments/*.json",
        "artifacts/speech/*.json",
        "access/devices.json",
        "access/computers.json",
        "access/server.json",
        "setup.json",
    }
    # A restore must never revive a revoked device or a weaker access mode: no
    # data snapshot and no configuration backup holds the access documents.
    (tmp_path / "access").mkdir()
    (tmp_path / "access" / "devices.json").write_text('{"format_version": 1, "devices": []}')
    (tmp_path / "access" / "computers.json").write_text('{"format_version": 1, "computers": []}')
    (tmp_path / "access" / "server.json").write_text('{"format_version": 1}')
    (tmp_path / "setup.json").write_text('{"format_version": 1, "status": "skipped"}')
    (tmp_path / "settings.json").write_text("{}")
    assert snapshot_document_paths(tmp_path) == ("settings.json",)
    assert configuration_paths(tmp_path) == ("settings.json",)


def test_snapshot_document_paths_lists_exactly_the_documents_in_scope(tmp_path: Path) -> None:
    documents = [
        "settings.json",
        "known_tools.json",
        "agents/main/agent.json",
        "agents/order.json",
        "agents/rename-pending.json",
        "agents/main/prompts/layout.json",
        "agents/main/librarian.json",
        "prompts/layout.json",
        "channels/telegram/channel.json",
        "projects/site/project.json",
        "cron/jobs.json",
        "bootstrap/jobs.json",
        "calendar/events.json",
        "skills/policy.json",
        "terminals/launch-history.json",
        "terminals/groups.json",
        "secrets.json",
        "extension-data/mcp/connections.json",
    ]
    others = [
        # Calendar actions are gone; a file an earlier version left is no longer read.
        "calendar/actions.json",
        "mcp/connections.json",
        "agents/main/memory.json",
        "agents/.staged/agent.json",
        "agents/main/.agent.json.tmp",
        # Plaintext OAuth token files before the Secret Store.
        "oauth/github-copilot-oauth.json",
        "workspaces/main/settings.json",
        "channels/telegram/state.json",
        # Blob sidecars are durable documents, but snapshots hold no blobs.
        "artifacts/attachments/att_000000000001.json",
        "artifacts/speech/aud_000000000001.json",
    ]
    for relative in documents + others:
        path = tmp_path.joinpath(*relative.split("/"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}", encoding="utf-8")
    (tmp_path / "cron" / "jobs.json.d").mkdir()

    assert snapshot_document_paths(tmp_path) == tuple(sorted(documents))
    assert snapshot_document_paths(tmp_path / "missing") == ()
    assert all(is_snapshot_document_path(relative) for relative in documents)
    assert not any(is_snapshot_document_path(relative) for relative in others)


@pytest.mark.parametrize(
    "path",
    [
        "",
        "/settings.json",
        "../settings.json",
        "agents//agent.json",
        "agents\\main\\agent.json",
        "C:settings.json",
        "agents/./agent.json",
        "SETTINGS.JSON",
    ],
)
def test_is_snapshot_document_path_rejects_unsafe_or_foreign_paths(path: str) -> None:
    assert not is_snapshot_document_path(path)

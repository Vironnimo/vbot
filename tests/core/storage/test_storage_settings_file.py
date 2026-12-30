"""The ``settings.json`` file: format, unknown fields, patches, invalid files and caching."""

from __future__ import annotations

import errno
import io
import json
import os
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from typing import Any

import pytest

from core.settings import validate_settings_file
from core.settings.paths import SettingsPathError, parse_patch_operations
from core.storage import SettingsConflictError, StorageError, StorageManager
from core.storage import storage as storage_module
from core.utils import atomic
from tests.core.database.database_test_support import frozen_members


def _write_raw(storage: StorageManager, content: str | bytes) -> None:
    storage.settings_path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, str):
        content = content.encode("utf-8")
    storage.settings_path.write_bytes(content)


def _on_disk(storage: StorageManager) -> dict[str, Any]:
    document: dict[str, Any] = json.loads(storage.settings_path.read_text(encoding="utf-8"))
    return document


def test_settings_round_trip_as_a_versioned_sorted_document(tmp_path: Path) -> None:
    storage = StorageManager(tmp_path)
    assert storage.load_settings() == {}
    settings = {"port": 8420, "keep_awake": True, "timezone": "Europe/Berlin"}

    storage.save_settings(settings)

    assert storage.load_settings() == settings
    text = storage.settings_path.read_text(encoding="utf-8")
    assert text.endswith("\n")
    assert list(json.loads(text)) == ["format_version", "keep_awake", "port", "timezone"]
    assert json.loads(text)["format_version"] == 1


def test_settings_keep_the_effective_extension_config_when_stored_names_collide(
    tmp_path: Path,
) -> None:
    storage = StorageManager(tmp_path)
    shadowed = {"value": 1, "old": True}
    # Recursive sorting would make the inactive config win after an unrelated save.
    config = {"sample": shadowed, " sample ": {"value": 2}}
    _write_raw(storage, json.dumps({"format_version": 1, "extensions": {"config": config}}))
    storage.update_settings_sections({"server": {"keep_awake": True}})
    section = storage.load_extensions_settings()
    assert section["config"] == {"sample": {"value": 2}}

    # Enable/disable writes the complete effective section back.
    storage.update_settings_sections(
        {"extensions": {**section, "disabled": ["other"]}}, base={"extensions": section}
    )
    assert _on_disk(storage)["extensions"]["config"] == config

    path = 'extensions.config["sample"]["value"]'
    storage.patch_settings(parse_patch_operations([{"op": "set", "path": path, "value": 3}]))
    assert storage.load_extensions_settings()["config"] == {"sample": {"value": 3}}
    storage.patch_settings(parse_patch_operations([{"op": "unset", "path": path}]))
    assert storage.load_extensions_settings()["config"] == {"sample": {}}
    assert _on_disk(storage)["extensions"]["config"] == {"sample": shadowed, " sample ": {}}

    # Neither a patch nor a full section replacement can silently delete hidden data.
    saved = storage.settings_path.read_bytes()
    with pytest.raises(SettingsPathError):
        storage.patch_settings(
            parse_patch_operations([{"op": "unset", "path": 'extensions.config["sample"]'}])
        )
    with pytest.raises(StorageError):
        storage.update_settings_sections({"extensions": {}})
    assert storage.settings_path.read_bytes() == saved


@pytest.mark.parametrize("mutation", ["save", "update", "patch"])
def test_settings_reads_continue_while_a_write_waits_for_a_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutation: str
) -> None:
    storage = StorageManager(tmp_path)
    storage.save_settings({"keep_awake": False})
    original = storage.settings_path.read_bytes()

    def change() -> None:
        if mutation == "save":
            storage.save_settings({"keep_awake": True})
        elif mutation == "update":
            storage.update_settings_sections({"server": {"keep_awake": True}})
        else:
            storage.patch_settings(
                parse_patch_operations([{"op": "set", "path": "server.keep_awake", "value": True}])
            )

    with ThreadPoolExecutor(max_workers=2) as executor:
        with frozen_members(tmp_path, monkeypatch) as gate:
            writing = executor.submit(change)
            assert gate.waiting.acquire(timeout=2)
            # These reads take the same lock as Event Loop Settings consumers.
            assert executor.submit(storage.load_settings).result(timeout=2) == {"keep_awake": False}
            assert executor.submit(storage.load_model_task_settings).result(timeout=2) == {}
            assert storage.settings_path.read_bytes() == original
            assert not writing.done()
        writing.result(timeout=2)

    assert storage.load_settings() == {"keep_awake": True}
    assert gate.capture is not None
    assert (gate.capture.attempts, gate.capture.waited_changes) == (1, 1)


def test_settings_recheck_a_preview_after_unlocked_session_resolution(tmp_path: Path) -> None:
    storage = StorageManager(tmp_path)
    storage.save_settings({"debug": {"trace_limit": 80}})

    def resolve(previous: dict[str, Any], candidate: dict[str, Any]) -> None:
        assert previous["debug"]["trace_limit"] == 80
        assert candidate["debug"]["trace_limit"] == 50
        assert workers.submit(storage.load_settings).result(timeout=2) == previous
        storage.save_settings({"debug": {"trace_limit": 90}})

    with ThreadPoolExecutor(max_workers=1) as workers, pytest.raises(SettingsConflictError):
        storage.update_settings_sections(
            {"debug": {"trace_limit": 50}},
            base={"debug": {"trace_limit": 80}},
            before_write=resolve,
        )

    assert storage.load_settings() == {"debug": {"trace_limit": 90}}


def test_managers_for_one_settings_path_serialize_read_modify_write(tmp_path: Path) -> None:
    sibling = tmp_path / "child"
    sibling.mkdir()
    first = StorageManager(tmp_path)
    second = StorageManager(sibling / "..")
    entered = Event()
    release = Event()

    def change(settings: dict[str, Any]) -> None:
        entered.set()
        assert release.wait(2)
        settings["keep_awake"] = True

    with ThreadPoolExecutor(max_workers=2) as workers:
        writing = workers.submit(first.update_settings, change)
        try:
            assert entered.wait(2)
            # Probe lock admission without timing a second blocked worker.
            acquired = second._settings_lock.acquire(blocking=False)
            if acquired:
                second._settings_lock.release()
            assert not acquired
            another = workers.submit(second.set_model_favorite, "openai/two", True)
        finally:
            release.set()
        writing.result(timeout=2)
        another.result(timeout=2)

    assert second.load_settings() == {"keep_awake": True, "model_favorites": ["openai/two"]}


def test_save_settings_rejects_unserializable_values(tmp_path: Path) -> None:
    storage = StorageManager(tmp_path)

    with pytest.raises(StorageError):
        storage.save_settings({"path": object()})

    assert "path" not in _on_disk(storage)


def test_settings_updates_keep_unknown_fields_on_disk_at_every_modeled_level(
    tmp_path: Path,
) -> None:
    storage = StorageManager(tmp_path)
    _write_raw(
        storage,
        json.dumps(
            {
                "format_version": 1,
                "future_top_level": {"kept": True},
                "appearance": {"language": "en", "future_appearance": 1},
                "librarian": {"model": "old/model", "future_librarian": {"kept": True}},
                "providers": {
                    "custom": {
                        "local": {
                            "name": "Local",
                            "adapter": "openai_compatible",
                            "base_url": "http://127.0.0.1:1234/v1",
                            "auth": "none",
                            "future_provider_field": "x",
                            "models": {"m": {"name": "M", "future_model_field": 2}},
                        }
                    }
                },
            }
        ),
    )

    loaded = storage.load_settings()
    storage.update_settings_sections({"appearance": {"language": "en", "chat_width": "wide"}})
    storage.update_settings(lambda settings: settings.update({"keep_awake": True}))

    assert "future_top_level" not in loaded
    assert loaded["appearance"] == {"language": "en"}
    assert loaded["librarian"] == {}
    assert "future_provider_field" not in loaded["providers"]["custom"]["local"]
    on_disk = _on_disk(storage)
    assert on_disk["future_top_level"] == {"kept": True}
    assert on_disk["appearance"]["future_appearance"] == 1
    assert on_disk["appearance"]["chat_width"] == "wide"
    assert on_disk["keep_awake"] is True
    assert on_disk["librarian"] == {"future_librarian": {"kept": True}}
    local = on_disk["providers"]["custom"]["local"]
    assert local["future_provider_field"] == "x"
    assert local["models"]["m"]["future_model_field"] == 2


@pytest.mark.parametrize("mutation", ["patch", "section", "save"])
def test_settings_writes_remove_only_the_retired_librarian_model(
    tmp_path: Path, mutation: str
) -> None:
    storage = StorageManager(tmp_path)
    original = {"enabled": True, "model": "old/model", "future_option": {"kept": True}}
    _write_raw(storage, json.dumps({"format_version": 1, "librarian": original}))

    assert storage.load_librarian_settings()["enabled"] is True
    assert _on_disk(storage)["librarian"] == original
    if mutation == "patch":
        storage.patch_settings(
            parse_patch_operations([{"op": "set", "path": "librarian.enabled", "value": False}])
        )
    elif mutation == "section":
        storage.update_settings_sections({"librarian": {"enabled": False}})
    else:
        storage.save_settings({"librarian": {**original, "enabled": False}})

    saved = _on_disk(storage)["librarian"]
    assert "model" not in saved
    assert saved["future_option"] == {"kept": True}
    assert storage.load_librarian_settings()["enabled"] is False


@pytest.mark.parametrize("mutation", ["patch", "section"])
def test_reset_last_agent_default_keeps_unknown_siblings(tmp_path: Path, mutation: str) -> None:
    storage = StorageManager(tmp_path)
    storage.save_settings(
        {
            "defaults": {
                "agent": {"temperature": 0.2, "future_agent_option": {"enabled": True}},
                "future_defaults_option": "retained",
            }
        }
    )

    if mutation == "patch":
        operations = parse_patch_operations([{"op": "unset", "path": "defaults.agent.temperature"}])
        storage.patch_settings(operations)
    else:
        storage.update_settings_sections({"defaults": {"agent": {"temperature": None}}})

    assert storage.load_defaults() == {}
    assert _on_disk(storage)["defaults"] == {
        "agent": {"future_agent_option": {"enabled": True}},
        "future_defaults_option": "retained",
    }


@pytest.mark.parametrize("mutation", ["patch", "section"])
def test_remove_last_task_binding_keeps_unknown_siblings_only(
    tmp_path: Path, mutation: str
) -> None:
    storage = StorageManager(tmp_path)
    storage.save_settings(
        {
            "model_tasks": {
                "text_to_speech": {"target": "openai/tts-1", "future_option": True},
                "future_task": {"target": "future/target"},
            }
        }
    )

    if mutation == "patch":
        operations = parse_patch_operations(
            [{"op": "unset", "path": 'model_tasks["text_to_speech"].target'}]
        )
        storage.patch_settings(operations)
    else:
        storage.update_model_task_settings({"text_to_speech": {"target": ""}})

    assert storage.load_model_task_settings() == {}
    assert _on_disk(storage)["model_tasks"] == {"future_task": {"target": "future/target"}}


def test_reset_missing_settings_does_not_create_empty_containers(tmp_path: Path) -> None:
    storage = StorageManager(tmp_path)

    storage.update_settings_sections({"defaults": {"agent": {"temperature": None}}})
    storage.update_model_task_settings({"text_to_speech": {"target": ""}})

    assert storage.load_settings() == {}


@pytest.mark.parametrize("reset", ["last_field", "whole_policy"])
@pytest.mark.parametrize("unknown_field", [False, True])
def test_reset_model_routing_override_prunes_only_after_preserving_unknown_fields(
    tmp_path: Path, reset: str, unknown_field: bool
) -> None:
    storage = StorageManager(tmp_path)
    default_policy = {"mode": "allowed", "providers": ["approved"], "allow_fallbacks": False}
    storage.save_settings(
        {
            "providers": {
                "openrouter": {
                    "routing": {
                        "default": default_policy,
                        "models": {
                            "test/model": {
                                "mode": "automatic",
                                **({"future_option": "retained"} if unknown_field else {}),
                            },
                            "future/model": {"future_option": "retained"},
                        },
                        "future_routing": True,
                    },
                    "future_openrouter": True,
                },
                "future_provider": True,
            }
        }
    )
    path = 'providers.openrouter.routing.models["test/model"]'
    if reset == "last_field":
        path += ".mode"
    operations = parse_patch_operations([{"op": "unset", "path": path}])

    _previous, candidate, changed = storage.patch_settings(operations)
    assert changed == (path,)

    routing = storage.load_openrouter_routing_settings()
    keeps_policy = reset == "last_field" and unknown_field
    if keeps_policy:
        assert candidate["providers"]["openrouter"]["routing"]["models"]["test/model"] == {}
        assert routing["models"]["test/model"] == {
            "mode": "automatic",
            "providers": [],
            "blocked": [],
            "allow_fallbacks": True,
        }
    else:
        assert "test/model" not in routing["models"]
    assert routing["default"] == {**default_policy, "blocked": []}
    on_disk = _on_disk(storage)["providers"]
    assert on_disk["future_provider"] is True
    assert on_disk["openrouter"]["future_openrouter"] is True
    assert on_disk["openrouter"]["routing"]["future_routing"] is True
    expected = {"future/model": {"future_option": "retained"}}
    if keeps_policy:
        expected["test/model"] = {"future_option": "retained"}
    assert on_disk["openrouter"]["routing"]["models"] == expected


def test_empty_and_unknown_only_model_policies_keep_automatic_meaning(tmp_path: Path) -> None:
    storage = StorageManager(tmp_path)
    storage.save_settings(
        {
            "providers": {
                "openrouter": {
                    "routing": {
                        "default": {
                            "mode": "allowed",
                            "providers": ["approved"],
                            "allow_fallbacks": False,
                        },
                        "models": {
                            "empty/model": {},
                            "future/model": {"future_option": "retained"},
                            "explicit/model": {"mode": "automatic"},
                        },
                    }
                }
            }
        }
    )
    operations = parse_patch_operations(
        [{"op": "unset", "path": 'providers.openrouter.routing.models["future/model"].mode'}]
    )

    previous, candidate, changed = storage.patch_settings(operations)
    assert changed == ()
    assert candidate == previous
    storage.set_provider_connection_enabled("openrouter:api-key", True)

    routing = storage.load_openrouter_routing_settings()
    automatic = {"mode": "automatic", "providers": [], "blocked": [], "allow_fallbacks": True}
    assert routing["models"] == dict.fromkeys(
        ("empty/model", "future/model", "explicit/model"), automatic
    )
    assert _on_disk(storage)["providers"]["openrouter"]["routing"]["models"]["future/model"] == {
        **automatic,
        "future_option": "retained",
    }


def test_patch_runtime_validation_sees_only_known_fields_and_precedes_write(tmp_path: Path) -> None:
    storage = StorageManager(tmp_path)
    storage.save_settings({"web_search": {"provider": "searxng", "future_option": "retained"}})
    original = storage.settings_path.read_bytes()
    operations = parse_patch_operations([{"op": "unset", "path": "web_search.provider"}])

    def reject(previous: dict[str, Any], candidate: dict[str, Any]) -> None:
        assert previous == {"web_search": {"provider": "searxng"}}
        assert candidate == {"web_search": {}}
        raise ValueError("runtime validation failed")

    with pytest.raises(ValueError, match="runtime validation failed"):
        storage.patch_settings(operations, validate_candidate=reject)
    assert storage.settings_path.read_bytes() == original


def test_patch_still_rejects_new_unknown_fields(tmp_path: Path) -> None:
    storage = StorageManager(tmp_path)
    storage.save_settings({"providers": {"future_option": "retained"}})
    original = storage.settings_path.read_bytes()
    operations = parse_patch_operations(
        [{"op": "set", "path": "providers.openrouter.routing.default", "value": {"typo": True}}]
    )

    with pytest.raises(SettingsPathError, match="unsupported"):
        storage.patch_settings(operations)
    assert storage.settings_path.read_bytes() == original


def test_duplicate_keys_use_the_last_value_but_block_settings_writes(tmp_path: Path) -> None:
    storage = StorageManager(tmp_path)
    original = rb'{"format_version":1,"debug":{"enabled":true,"\u0065nabled":false}}'
    _write_raw(storage, original)
    assert storage.load_settings()["debug"]["enabled"] is False
    report = validate_settings_file(storage.settings_path)
    assert report.ok
    assert [(item.code, item.path) for item in report.diagnostics] == [
        ("duplicate_key", "$.debug.enabled")
    ]
    with pytest.raises(StorageError, match=r"debug\.enabled"):
        storage.update_settings(lambda _: pytest.fail("Mutation started on an ambiguous file"))
    with pytest.raises(StorageError, match=r"debug\.enabled"):
        storage.patch_settings(
            parse_patch_operations([{"op": "set", "path": "server.keep_awake", "value": True}])
        )
    assert storage.settings_path.read_bytes() == original


def test_settings_written_by_a_newer_vbot_are_not_used_or_overwritten(tmp_path: Path) -> None:
    storage = StorageManager(tmp_path)
    original = '{"format_version": 2, "keep_awake": true}'
    _write_raw(storage, original)

    assert storage.load_settings() == {}
    with pytest.raises(StorageError, match="written by a newer vBot"):
        storage.update_settings(lambda settings: settings.update({"keep_awake": False}))
    with pytest.raises(StorageError, match="Refusing to overwrite Settings file"):
        storage.save_settings({"keep_awake": False})
    with pytest.raises(StorageError, match="written by a newer vBot"):
        storage.patch_settings(
            parse_patch_operations([{"op": "unset", "path": "server.keep_awake"}])
        )
    assert storage.settings_path.read_text(encoding="utf-8") == original


@pytest.mark.parametrize(
    ("content", "usable"),
    [
        pytest.param("[]", {}, id="non-object"),
        pytest.param("{", {}, id="invalid-json"),
        pytest.param(
            '{"format_version":2,"format_version":1,"keep_awake":true}',
            {},
            id="ambiguous-version",
        ),
        pytest.param(
            '{"defaults": {"agent": {"permission_rules": {"read": "work_area"}}}',
            {"defaults": {"agent": {"permission_rules": "invalid"}}},
            id="invalid-json-with-permission-rules",
        ),
        *[
            pytest.param(
                content.encode(encoding),
                {"defaults": {"agent": {"permission_rules": "invalid"}}},
                id=f"permission-rules-{case}",
            )
            for case, content, encoding in [
                (
                    "escaped-key-invalid-version",
                    r'{"format_version": 2, "defaults": {"agent": '
                    r'{"permiss\u0069on_rules": {"read": "work_area"}}}}',
                    "utf-8",
                ),
                (
                    "escaped-key-invalid-json",
                    r'{"defaults": {"agent": {"\u0070ermission_rules": {"read": "work_area"}}}',
                    "utf-8",
                ),
                (
                    "escaped-key-utf16",
                    r'{"defaults": {"agent": {"permission\u005frules": {"read": "work_area"}}}}',
                    "utf-16-be",
                ),
                (
                    "key-utf32",
                    '{"defaults": {"agent": {"permission_rules": {"read": "work_area"}}}}',
                    "utf-32-le",
                ),
            ]
        ],
        pytest.param(
            json.dumps(
                {
                    "format_version": 1,
                    "providers": {
                        "connections": None,
                        "openrouter": {"routing": None},
                        "custom": {
                            "local": {
                                "name": "Local",
                                "adapter": "openai_compatible",
                                "base_url": "http://localhost/v1",
                            },
                            "broken": {
                                "name": "Broken",
                                "adapter": "openai_compatible",
                                "base_url": "http://[bad",
                            },
                        },
                    },
                    "extensions": {"disabled": [False, "disabled"], "config": {" ": {}, "ok": {}}},
                    "model_tasks": {
                        "speech_to_text": {},
                        "text_to_speech": {"target": "local/speaker"},
                    },
                    "speech": {"transcription_audio": {"format": "flac"}},
                    "recall": {"backend": None},
                    "web_search": {"provider": None, "default_count": None},
                }
            ),
            {
                "providers": {
                    "custom": {
                        "local": {
                            "name": "Local",
                            "adapter": "openai_compatible",
                            "base_url": "http://localhost/v1",
                        }
                    }
                },
                "extensions": {"disabled": ["disabled"], "config": {"ok": {}}},
                "model_tasks": {"text_to_speech": {"target": "local/speaker"}},
            },
            id="isolated-provider-task-and-extension-records",
        ),
        pytest.param(
            '{"format_version":1,"keep_awake":true,"extensions":{"config":{"unused":{"value":'
            + "[" * 160
            + "0"
            + "]" * 160
            + "}}}}",
            None,
            id="excessive-option-nesting",
        ),
        pytest.param(b'{"appearance":{"language":"\xff"}}', {}, id="non-utf8"),
        pytest.param(
            '{"format_version": 1, "server_port": 8500, "compaction": {"enabled": "yes"}}',
            {"server_port": 8500},
            id="invalid-field",
        ),
        pytest.param(
            '{"format_version": 1, "keep_awake": true, "appearance": {"chat_width": []}}',
            None,
            id="container-value",
        ),
        pytest.param(
            '{"format_version": 1, "keep_awake": true, "compaction": {"trigger": {"threshold": '
            + "9" * 400
            + "}}}",
            None,
            id="float-overflow",
        ),
        *[
            pytest.param(
                '{"format_version": 1, "keep_awake": true, ' + (section % number) + "}",
                None,
                id=f"{owner}-{number}",
            )
            for owner, section in [
                (
                    "extensions",
                    '"extensions": {"config": {"audit": {"nested": [{"amount": %s}]}}}',
                ),
                (
                    "model-tasks",
                    '"model_tasks": {"speech_to_text": {"target": "openai/a::key", '
                    '"options": {"nested": [{"amount": %s}]}}}',
                ),
                (
                    "custom-defaults",
                    '"providers": {"custom": {"audit": {"name": "Audit", '
                    '"adapter": "openai_compatible", "base_url": "http://localhost/v1", '
                    '"auth": "none", "defaults": {"nested": [{"amount": %s}]}}}}',
                ),
                (
                    "custom-task-options",
                    '"providers": {"custom": {"audit": {"name": "Audit", '
                    '"adapter": "openai_compatible", "base_url": "http://localhost/v1", '
                    '"auth": "none", "models": {"chat": {"capabilities": '
                    '{"task_options": {"nested": [{"amount": %s}]}}}}}}}',
                ),
            ]
            for number in ["1e999", "NaN", "Infinity", "-Infinity"]
        ],
    ],
)
def test_invalid_settings_file_degrades_reads_and_refuses_updates(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    content: str | bytes,
    usable: dict[str, Any] | None,
) -> None:
    """Reads keep valid siblings and warn once; writes never replace the user's file."""
    storage = StorageManager(tmp_path)
    _write_raw(storage, content)
    original = storage.settings_path.read_bytes()

    with caplog.at_level("WARNING"):
        loaded = storage.load_settings()
        storage.load_settings()

    assert loaded == ({"keep_awake": True} if usable is None else usable)
    assert len(caplog.records) == 1
    assert not validate_settings_file(storage.settings_path).ok
    with pytest.raises(StorageError):
        storage.update_settings(lambda settings: settings.update({"keep_awake": False}))
    assert storage.settings_path.read_bytes() == original


def test_settings_json_integer_limit_is_reported_without_overwriting(tmp_path: Path) -> None:
    storage = StorageManager(tmp_path)
    previous_limit = sys.get_int_max_str_digits()
    try:
        sys.set_int_max_str_digits(640)
        original = '{"unknown": ' + "9" * 641 + "}"
        _write_raw(storage, original)

        assert storage.load_settings() == {}
        assert not validate_settings_file(storage.settings_path).ok
        with pytest.raises(StorageError):
            storage.update_settings(lambda settings: settings.update({"keep_awake": False}))
        assert storage.settings_path.read_text(encoding="utf-8") == original
    finally:
        sys.set_int_max_str_digits(previous_limit)


def _age(path: Path, *, seconds: float = 60.0) -> None:
    """Move a file's mtime out of the racy window, as if written a while ago."""
    past = time.time_ns() - int(seconds * 1_000_000_000)
    os.utime(path, ns=(past, past))


def _count_settings_reads(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    reads: list[Path] = []
    load = storage_module.load_runtime_settings_json

    def counting(path: Path) -> Any:
        reads.append(path)
        return load(path)

    monkeypatch.setattr(storage_module, "load_runtime_settings_json", counting)
    return reads


def test_unchanged_settings_are_served_from_memory_as_independent_copies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = StorageManager(tmp_path)
    storage.save_settings({"defaults": {"agent": {"temperature": 0.5}}, "keep_awake": True})
    _age(storage.settings_path)
    reads = _count_settings_reads(monkeypatch)

    first = storage.load_settings()
    first["defaults"]["agent"]["temperature"] = 1.0
    first["keep_awake"] = False
    second = storage.load_settings()

    assert second == {"defaults": {"agent": {"temperature": 0.5}}, "keep_awake": True}
    assert len(reads) == 1
    assert storage.load_defaults() == {"agent": {"temperature": 0.5}}

    def reject_full_decode(*args: object, **kwargs: object) -> None:
        pytest.fail("warm section reads must reuse the parsed Settings")

    with monkeypatch.context() as section_reads:
        section_reads.setattr(storage_module.json, "loads", reject_full_decode)
        defaults = storage.load_defaults()
        defaults["agent"]["temperature"] = 1.0
        assert storage.load_defaults() == {"agent": {"temperature": 0.5}}
    assert storage.load_settings() == second
    assert len(reads) == 1


def test_settings_changes_are_read_after_every_kind_of_write(tmp_path: Path) -> None:
    storage = StorageManager(tmp_path)
    _write_raw(storage, '{"format_version": 1, "port": 8421}')
    _age(storage.settings_path)
    assert storage.load_settings() == {"port": 8421}
    # The settings revision changes only when the served Settings may have.
    revision = storage.settings_revision
    storage.load_settings()
    assert storage.settings_revision == revision

    # An external in-place edit of the same size keeps the file identity.
    storage.settings_path.write_text('{"format_version": 1, "port": 8422}', encoding="utf-8")
    assert storage.load_settings() == {"port": 8422}
    assert storage.settings_revision != revision

    _age(storage.settings_path)
    storage.load_settings()
    revision = storage.settings_revision
    storage.save_settings({"keep_awake": True, "port": 8426})
    assert storage.settings_revision != revision
    assert storage.load_settings() == {"keep_awake": True, "port": 8426}

    storage.settings_path.unlink()
    assert storage.load_settings() == {}


@pytest.mark.parametrize("failure", [errno.EACCES, errno.ENOENT], ids=["locked", "dangling-link"])
def test_a_settings_file_that_cannot_be_read_keeps_the_last_loaded_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: int
) -> None:
    """A passing read failure is no file version: it never turns into cached defaults.

    Before the first load, defaults hold but default Permission Rules are unknown.
    """
    storage = StorageManager(tmp_path)
    path = storage.settings_path
    _write_raw(storage, '{"format_version": 1, "port": 8421}')
    _age(path, seconds=120)
    real_open = io.open

    def unreadable(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        # The entry exists even if opening it reports a missing link target.
        if isinstance(file, (str, os.PathLike)) and Path(file) == path and "r" in mode:
            raise OSError(failure, os.strerror(failure), file)
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(io, "open", unreadable)
    with pytest.raises(StorageError):
        storage.load_archive_settings(strict=True)
    assert storage.load_settings() == {"defaults": {"agent": {"permission_rules": "invalid"}}}
    monkeypatch.undo()
    assert storage.load_settings() == {"port": 8421}
    _write_raw(storage, '{"format_version": 1, "port": 8422}')
    _age(path)

    monkeypatch.setattr(io, "open", unreadable)
    assert storage.load_settings() == {"port": 8421}

    monkeypatch.undo()
    assert storage.load_settings() == {"port": 8422}

    storage.save_settings({"port": 8423})
    monkeypatch.setattr(io, "open", unreadable)
    assert storage.load_settings() == {"port": 8423}


@pytest.mark.parametrize("after_publish", [False, True], ids=["replace", "directory-sync"])
def test_failed_settings_save_retains_the_version_visible_on_disk(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deny_access: Callable[[Path], None],
    after_publish: bool,
) -> None:
    storage = StorageManager(tmp_path)
    storage.save_settings({"port": 8421, "future": True})

    def fail(_source: Path, _target: Path) -> None:
        deny_access(storage.settings_path)
        raise OSError(errno.EIO, "controlled I/O error")

    monkeypatch.setattr(
        atomic, "_fsync_replace_directories" if after_publish else "replace_path", fail
    )
    with pytest.raises(StorageError) as failure:
        storage.update_settings(lambda settings: settings.update({"port": 8422}))

    assert isinstance(failure.value.__cause__, atomic.AtomicWriteSyncError) == after_publish
    expected = {"port": 8422 if after_publish else 8421}
    assert storage.load_settings() == expected
    monkeypatch.undo()
    assert _on_disk(storage) == {"format_version": 1, "future": True, **expected}


def test_recently_written_settings_are_reread_even_with_an_identical_stamp(
    tmp_path: Path,
) -> None:
    """Two writes in one filesystem timestamp tick must not look unchanged."""
    storage = StorageManager(tmp_path)
    path = storage.settings_path
    _write_raw(storage, '{"format_version": 1, "port": 8421}')
    stamp = path.stat().st_mtime_ns
    assert storage.load_settings() == {"port": 8421}

    path.write_text('{"format_version": 1, "port": 8422}', encoding="utf-8")
    os.utime(path, ns=(stamp, stamp))

    assert storage.load_settings() == {"port": 8422}

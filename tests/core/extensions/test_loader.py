"""``ExtensionRegistry.load`` discovery, roots, records and fail-open loading.

Covers the accepted entry-point shapes, name order within a root and root order
across roots (data dir, extra roots, bundled copies), what each record reports
(manifest, config, disabled, overridden), and that every kind of load failure
fails only its own Extension. Loaded Extensions report through a ``run_start``
marker, so behavior is observed through real dispatch.
"""

from __future__ import annotations

import json
import os
import py_compile
import sys
import types
from collections.abc import Callable
from importlib.machinery import SourceFileLoader
from pathlib import Path

import pytest

from core.extensions import (
    API_VERSION,
    ExtensionDocumentation,
    ExtensionRegistry,
    _loading,
    purge_extension_modules,
)
from core.utils.file_status import stat_or_none
from tests.core.extensions.extension_test_support import (
    fire_run_start,
    marker_lines,
    marker_source,
    record,
    write_extension,
    write_package,
)

_RAISES_ON_IMPORT = "raise RuntimeError('must never be imported')\n"


def _import_marker_source(name: str, marker: Path) -> str:
    """Module that records *name* at import time, before ``register`` runs."""
    return (
        "import pathlib\n"
        f"with pathlib.Path({str(marker)!r}).open('a', encoding='utf-8') as fh:\n"
        f"    fh.write({name!r} + '\\n')\n"
        "def register(api):\n"
        "    pass\n"
    )


def test_packaged_extension_loads_precompiled_entry_and_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundled = tmp_path / "app" / "resources" / "extensions"
    package = write_package(bundled, "prepared", "from .helper import register\n")
    (package / "helper.py").write_text("def register(api): pass\n", encoding="utf-8")
    for source in package.glob("*.py"):
        py_compile.compile(
            str(source),
            doraise=True,
            invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH,
        )
    monkeypatch.setattr(_loading, "_PACKAGED_EXTENSIONS", bundled)
    monkeypatch.setattr(
        SourceFileLoader, "source_to_code", lambda *args, **kwargs: pytest.fail("recompiled source")
    )
    registry = ExtensionRegistry.load(tmp_path / "extensions", bundled_dir=bundled)
    assert record(registry, "prepared").status == "loaded"


def test_entry_point_shapes_load_in_name_order_with_extra_roots_last(tmp_path: Path) -> None:
    root, extra = tmp_path / "extensions", tmp_path / "extra"
    marker = tmp_path / "marker.txt"
    # An async register() completes before apply even without a running loop.
    write_extension(root, "zeta", marker_source(marker, "zeta", asynchronous=True))
    # Directory entry points resolve relative imports inside their package.
    for name, entry in (("alpha", "__init__.py"), ("mike", "extension.py")):
        package = write_package(root, name, "from .helper import register\n", entry=entry)
        (package / "helper.py").write_text(marker_source(marker, name), encoding="utf-8")
    # A module without register() loads but contributes nothing.
    write_extension(root, "no_register", "VALUE = 1\n")
    write_extension(extra, "extra_ext", marker_source(marker, "extra_ext"))

    registry = ExtensionRegistry.load(root, [extra], bundled_dir=tmp_path / "missing-bundled")
    fire_run_start(registry)

    assert marker_lines(marker) == ["alpha", "mike", "zeta", "extra_ext"]
    assert [(item.name, item.status) for item in registry.records()] == [
        ("alpha", "loaded"),
        ("mike", "loaded"),
        ("no_register", "loaded"),
        ("zeta", "loaded"),
        ("extra_ext", "loaded"),
    ]
    assert registry.diagnostics() == []


def test_missing_or_unreadable_roots_yield_no_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    missing = ExtensionRegistry.load(tmp_path / "does-not-exist")
    fire_run_start(missing)
    assert missing.records() == []

    root = tmp_path / "extensions"
    root.mkdir()
    original_iterdir = Path.iterdir

    def fail_target_iterdir(path: Path):
        if path == root:
            raise PermissionError("denied")
        return original_iterdir(path)

    monkeypatch.setattr(Path, "iterdir", fail_target_iterdir)

    assert ExtensionRegistry.load(root).records() == []
    assert str(root) in caplog.text


@pytest.mark.parametrize(
    "blocked",
    ["disabled", "file", "package", "entry", "module_link", "entry_link", "manifest_link"],
)
def test_earlier_roots_shadow_bundled_copies_even_when_disabled(
    tmp_path: Path, deny_access: Callable[[Path], None], blocked: str
) -> None:
    data_dir, extra, bundled = tmp_path / "extensions", tmp_path / "extra", tmp_path / "bundled"
    marker = tmp_path / "marker.txt"
    write_extension(data_dir, "from_data", marker_source(marker, "from_data"))
    if blocked in {"package", "entry", "entry_link", "manifest_link"}:
        gated = write_package(data_dir, "gated", marker_source(marker, "gated"))
        denied = gated if blocked == "package" else gated / "__init__.py"
        gated_entry = gated / "__init__.py"
    else:
        gated_entry = write_extension(data_dir, "gated", marker_source(marker, "gated"))
        denied = gated_entry
    write_extension(extra, "from_extra", marker_source(marker, "from_extra"))
    write_extension(bundled, "bundled_only", marker_source(marker, "bundled_only"))
    # Bundled copies of claimed names would raise if they were ever imported.
    for name in ("from_data", "gated", "from_extra"):
        write_extension(bundled, name, _RAISES_ON_IMPORT)

    if blocked.endswith("_link"):
        if blocked == "manifest_link":
            denied = gated_entry.with_name("extension.json")
        else:
            denied.unlink()
        try:
            denied.symlink_to("unavailable")
        except OSError as exc:
            pytest.skip(f"Cannot create file symlinks: {exc}")
    elif blocked != "disabled":
        deny_access(denied)
    registry = ExtensionRegistry.load(
        data_dir,
        [extra],
        disabled={"gated"} if blocked == "disabled" else set(),
        bundled_dir=bundled,
    )
    fire_run_start(registry)

    # Exactly one copy of each name runs; disabling a name never activates another copy.
    assert marker_lines(marker) == ["from_data", "from_extra", "bundled_only"]
    assert record(registry, "gated").status == ("disabled" if blocked == "disabled" else "failed")
    assert record(registry, "gated").entry_path == gated_entry
    assert "gated" in (registry.installed_names() or ())
    assert record(registry, "from_extra").entry_path == extra / "from_extra.py"
    assert record(registry, "bundled_only").status == "loaded"
    overridden = {
        item.name: (item.entry_path, item.overridden_by)
        for item in registry.records()
        if item.status == "overridden"
    }
    assert overridden == {
        "from_data": (bundled / "from_data.py", str(data_dir / "from_data.py")),
        "gated": (bundled / "gated.py", str(gated_entry)),
        "from_extra": (bundled / "from_extra.py", str(extra / "from_extra.py")),
    }


@pytest.mark.parametrize("disabled", [False, True])
def test_same_root_name_conflict_reserves_owner_without_import(
    tmp_path: Path, disabled: bool
) -> None:
    root, bundled = tmp_path / "extensions", tmp_path / "bundled"
    marker = tmp_path / "imported.txt"
    source = _import_marker_source("conflict", marker)
    package = write_package(root, "weather", source, manifest="invalid JSON")
    module = write_extension(root, "weather", source)
    later = write_extension(bundled, "weather", source)
    later_package = write_package(bundled, "weather", source)
    write_extension(bundled, "unrelated", _import_marker_source("unrelated", marker))

    registry = ExtensionRegistry.load(
        root, disabled={"weather"} if disabled else set(), bundled_dir=bundled
    )

    conflict, *overridden = [item for item in registry.records() if item.name == "weather"]
    assert conflict.status == ("disabled" if disabled else "failed")
    assert conflict.manifest is None
    assert (
        conflict.error
        and str(module) in conflict.error
        and str(package / "__init__.py") in conflict.error
    )
    assert {item.entry_path for item in overridden if item.status == "overridden"} == {
        later,
        later_package / "__init__.py",
    }
    assert registry.installed_names() == {"weather", "unrelated"}
    assert marker_lines(marker) == ["unrelated"]


def test_unreadable_directory_with_py_suffix_keeps_both_possible_owners(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "extensions"
    package = write_package(root, "weather", "")
    dotted = write_package(root, "weather.py", "")

    def unknown_kind(path: Path, *, follow_symlinks: bool = True) -> os.stat_result | None:
        if path == dotted:
            raise PermissionError(path)
        return stat_or_none(path, follow_symlinks=follow_symlinks)

    with monkeypatch.context() as unavailable:
        unavailable.setattr(_loading, "stat_or_none", unknown_kind)
        registry = ExtensionRegistry.load(root)
    assert registry.installed_names() == {"weather", "weather.py"}
    conflict = record(registry, "weather")
    assert conflict.status == "failed" and conflict.error
    assert str(dotted) in conflict.error and str(package / "__init__.py") in conflict.error
    assert "access" in conflict.error

    assert [(item.name, item.status) for item in ExtensionRegistry.load(root).records()] == [
        ("weather", "loaded"),
        ("weather.py", "loaded"),
    ]


def test_loaded_records_carry_manifest_config_and_disabled_state(tmp_path: Path) -> None:
    root = tmp_path / "extensions"
    imported = tmp_path / "imported.txt"
    config_source = (
        "import json, pathlib\n"
        "def register(api):\n"
        f"    name = __name__.rsplit('.', 1)[-1]\n"
        f"    target = pathlib.Path({str(tmp_path)!r}) / (name + '.json')\n"
        "    target.write_text(json.dumps(api.config), encoding='utf-8')\n"
    )
    write_extension(root, "plain", "def register(api):\n    pass\n")
    write_package(
        root,
        "manifested",
        "def register(api):\n    pass\n",
        manifest={"version": "1.2.0", "description": "demo", "name": "Display Name"},
    )
    write_extension(root, "configured", config_source)
    write_extension(root, "configless", config_source)
    write_extension(root, "skipme", _import_marker_source("skipme", imported))

    registry = ExtensionRegistry.load(
        root, disabled={"skipme"}, config={"configured": {"token": "abc", "level": 3}}
    )

    plain = record(registry, "plain")
    assert (plain.status, plain.error, plain.manifest) == ("loaded", None, None)
    manifest = record(registry, "manifested").manifest
    assert manifest is not None
    assert (manifest.version, manifest.description, manifest.display_name) == (
        "1.2.0",
        "demo",
        "Display Name",
    )
    assert json.loads((tmp_path / "configured.json").read_text(encoding="utf-8")) == {
        "token": "abc",
        "level": 3,
    }
    assert json.loads((tmp_path / "configless.json").read_text(encoding="utf-8")) == {}
    # A disabled Extension is never imported.
    assert record(registry, "skipme").status == "disabled"
    assert marker_lines(imported) == []
    assert registry.diagnostics() == []


def test_each_load_failure_fails_only_its_extension(
    tmp_path: Path, deny_access: Callable[[Path], None]
) -> None:
    root = tmp_path / "extensions"
    marker, imported = tmp_path / "marker.txt", tmp_path / "imported.txt"
    noop = "def register(api):\n    pass\n"
    write_package(root, "bad_json", noop, manifest="{ not valid json")
    write_package(root, "bad_json_integer", noop, manifest='{"api_version":' + "9" * 5000 + "}")
    write_package(root, "bad_utf8", noop)
    (root / "bad_utf8" / "extension.json").write_bytes(b"\xff")
    write_package(root, "bad_version", noop, manifest={"version": 123})
    write_package(root, "bad_unicode", noop, manifest={"description": "\ud800"})
    unavailable = write_package(
        root,
        "unreadable_manifest",
        _import_marker_source("unreadable_manifest", imported),
        manifest={"api_version": API_VERSION + 1},
    )
    deny_access(unavailable / "extension.json")
    write_package(
        root,
        "future",
        _import_marker_source("future", imported),
        manifest={"api_version": API_VERSION + 1},
    )
    write_extension(root, "import_boom", "raise RuntimeError('import boom')\n")
    write_extension(root, "import_exited", "raise SystemExit(2)\n")
    write_extension(root, "register_exited", "def register(api):\n    raise SystemExit(2)\n")
    write_extension(
        root, "lazy_register", "def __getattr__(name):\n    raise ImportError('module absent')\n"
    )
    write_extension(root, "register_boom", "def register(api):\n    raise ValueError('nope')\n")
    write_extension(
        root,
        "register_cancelled",
        "import asyncio\ndef register(api):\n    raise asyncio.CancelledError()\n",
    )
    write_extension(
        root,
        "bad_settings",
        "def register(api):\n"
        "    api.register_settings([{'key': 'Bad', 'type': 'text', 'label': 'X'}])\n",
    )
    write_extension(
        root,
        "double_settings",
        "def register(api):\n"
        "    api.register_settings([{'key': 'a', 'type': 'text', 'label': 'A'}])\n"
        "    api.register_settings([{'key': 'b', 'type': 'text', 'label': 'B'}])\n",
    )
    write_extension(root, "healthy", marker_source(marker, "healthy"))
    padded = write_extension(root, " healthy ", _import_marker_source("padded", imported))
    package = write_package(
        root, " healthy", _import_marker_source("package", imported), manifest={"name": "Healthy"}
    )

    registry = ExtensionRegistry.load(root)
    fire_run_start(registry)

    expected = {
        " healthy ": padded.as_posix(),
        " healthy": package.as_posix(),
        "bad_json": "invalid JSON",
        "bad_json_integer": "invalid JSON",
        "bad_utf8": "not valid UTF-8",
        "bad_version": "version must be a string",
        "bad_unicode": "valid Unicode text",
        "unreadable_manifest": "cannot read extension.json",
        "future": "api_version",
        "import_boom": "import failed: import boom",
        "import_exited": "import failed:",
        "register_exited": "register() raised:",
        "lazy_register": "module absent",
        "register_boom": "register() raised: nope",
        "register_cancelled": "register() raised: CancelledError",
        "bad_settings": "Bad",
        "double_settings": "already declared",
    }
    errors = {item.name: item.error or "" for item in registry.diagnostics()}
    assert errors.keys() == expected.keys()
    assert {name: fragment in errors[name] for name, fragment in expected.items()} == dict.fromkeys(
        expected, True
    )
    assert record(registry, "healthy").status == "loaded"
    assert record(registry, " healthy").manifest is None
    assert marker_lines(marker) == ["healthy"]
    # Invalid names and unsupported manifests fail before import.
    assert marker_lines(imported) == []


@pytest.mark.parametrize("state", ["loaded", "disabled", "import", "register", "future", "entry"])
def test_manifest_documentation_survives_unavailable_code_without_reading_shadowed_copies(
    tmp_path: Path, deny_access: Callable[[Path], None], state: str
) -> None:
    root, bundled = tmp_path / "extensions", tmp_path / "bundled"
    imported = tmp_path / "imported.txt"
    source = _import_marker_source("documented", imported)
    if state == "import":
        source = "raise RuntimeError('import failed')\n"
    elif state == "register":
        source = "def register(api):\n    raise RuntimeError('registration failed')\n"
    documents = [
        {"path": "docs/setup.md", "title": "Setup", "description": "Configure the service."},
        {"path": "docs/cli.md", "title": "CLI", "description": "Use its operations."},
    ]
    package = write_package(
        root,
        "documented",
        source,
        manifest={
            "api_version": API_VERSION + (state == "future"),
            "documentation": documents,
        },
    )
    if state == "entry":
        deny_access(package / "__init__.py")
    # A later manifest must not replace, enrich or fail the winning declaration.
    write_package(bundled, "documented", _RAISES_ON_IMPORT, manifest="invalid JSON")

    registry = ExtensionRegistry.load(
        root, disabled={"documented"} if state == "disabled" else set(), bundled_dir=bundled
    )

    winner, shadowed = registry.records()
    assert winner.status == (state if state in {"loaded", "disabled"} else "failed")
    assert winner.manifest is not None
    assert winner.manifest.documentation == tuple(
        ExtensionDocumentation(**item) for item in documents
    )
    assert (shadowed.status, shadowed.manifest, shadowed.error) == ("overridden", None, None)
    assert marker_lines(imported) == (["documented"] if state == "loaded" else [])


@pytest.mark.parametrize(
    "documentation",
    [
        None,
        {},
        ["docs/cli.md"],
        [{"path": "docs/cli.md", "title": "CLI"}],
        [{"path": "docs/cli.md", "title": " ", "description": "Use the CLI."}],
        [{"path": "docs/cli.md", "title": "\ud800", "description": "Use the CLI."}],
        [{"path": "docs/cli.md", "title": "CLI", "description": "\ud800"}],
        [{"path": "docs/\ud800.md", "title": "CLI", "description": "Use the CLI."}],
        [
            {"path": "docs/cli.md", "title": "CLI", "description": "Use the CLI."},
            {"path": "docs/CLI.md", "title": "CLI", "description": "Same path on Windows."},
        ],
    ],
)
def test_invalid_documentation_metadata_isolated_without_importing_disabled_code(
    tmp_path: Path, documentation: object
) -> None:
    root = tmp_path / "extensions"
    for name in ("active", "disabled"):
        write_package(root, name, _RAISES_ON_IMPORT, manifest={"documentation": documentation})
    write_extension(root, "healthy", "def register(api):\n    pass\n")

    registry = ExtensionRegistry.load(root, disabled={"disabled"})

    assert [(item.name, item.status) for item in registry.records()] == [
        ("active", "failed"),
        ("disabled", "disabled"),
        ("healthy", "loaded"),
    ]
    for name in ("active", "disabled"):
        item = record(registry, name)
        assert item.manifest is None
        assert item.error and "documentation" in item.error


@pytest.mark.parametrize(
    "path",
    [
        "../outside.md",
        "/absolute.md",
        "C:/docs/cli.md",
        "docs\\cli.md",
        "docs//cli.md",
        "./docs/cli.md",
        "docs/NUL.md",
        "docs/cli.txt",
    ],
)
def test_documentation_paths_are_portable_confined_markdown_files(
    tmp_path: Path, path: str
) -> None:
    root = tmp_path / "extensions"
    write_package(
        root,
        "bad_path",
        _RAISES_ON_IMPORT,
        manifest={"documentation": [{"path": path, "title": "CLI", "description": "Use the CLI."}]},
    )

    item = record(ExtensionRegistry.load(root), "bad_path")

    assert item.status == "failed"
    assert item.error and "documentation[0].path" in item.error


def test_purge_removes_only_the_extension_namespace() -> None:
    for name in ("vbot_ext", "vbot_ext.pkg", "vbot_ext.pkg.sub"):
        sys.modules[name] = types.ModuleType(name)
    # Names that merely prefix the namespace without the dot boundary survive.
    survivors = {name: types.ModuleType(name) for name in ("vbot_extra", "vbot_extras_helper")}
    sys.modules.update(survivors)

    try:
        purge_extension_modules()

        assert not {"vbot_ext", "vbot_ext.pkg", "vbot_ext.pkg.sub"} & set(sys.modules)
        assert {name: sys.modules.get(name) for name in survivors} == survivors
    finally:
        for name in survivors:
            sys.modules.pop(name, None)

"""Managed Extension dependencies activate only for their exact runtime."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.extensions import dependencies
from core.extensions.config_validation import validate_extension_documents


def _runtime(version: Path, packages: list[dict[str, str]]) -> Path:
    runtime = version / "runtime"
    runtime.mkdir(parents=True)
    executable = runtime / "vBot.Server.exe"
    executable.write_text("", encoding="utf-8")
    (runtime / "vbot-runtime-inventory.json").write_text(
        json.dumps({"schema_version": 1, "packages": packages}), encoding="utf-8"
    )
    (version / "release.json").write_text(
        json.dumps(
            {
                "files": {
                    "runtime/python3.dll": "b" * 64,
                    "runtime/python314.dll": "a" * 64,
                }
            }
        ),
        encoding="utf-8",
    )
    return executable


@pytest.fixture
def managed_dependencies(tmp_path: Path) -> tuple[Path, Path, Path]:
    executable = _runtime(tmp_path / "versions" / "rel_a", [{"name": "Base.Pkg", "version": "1"}])
    runtime = dependencies.runtime_dependencies(executable.parent.parent)
    data = tmp_path / "data"
    site = data / "extension-dependencies" / runtime.fingerprint / "deps_one" / "site"
    site.mkdir(parents=True)
    (site / "run_me.pth").write_text(
        "import builtins; builtins.extension_pth_ran = True", encoding="utf-8"
    )
    (site.parent.parent / "active.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "compatibility": runtime.fingerprint,
                "requirements": "example==1\n",
                "site_relative": "deps_one/site",
            }
        ),
        encoding="utf-8",
    )
    return executable, data, site


def test_activate_adds_only_matching_site_without_processing_pth(
    managed_dependencies: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    executable, data, site = managed_dependencies
    paths = list(sys.path)
    monkeypatch.setattr(dependencies.sys, "executable", str(executable))
    monkeypatch.setattr(dependencies.sys, "path", paths)

    dependencies.activate(data)
    dependencies.activate(data)

    assert paths.count(str(site)) == 1
    assert not hasattr(__import__("builtins"), "extension_pth_ran")


def test_document_validator_imports_managed_dependencies_without_running_pth(
    managed_dependencies: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    executable, data, site = managed_dependencies
    # Model the packaged layout for dependency discovery while running the worker with
    # the test interpreter. The managed site must not be added to the parent process.
    monkeypatch.setattr(dependencies, "sys", SimpleNamespace(executable=str(executable)))
    (site / "scout_managed_test_dependency.py").write_text("VERSION = 1\n", encoding="utf-8")
    extension = data / "extensions" / "example"
    extension.mkdir(parents=True)
    (extension / "__init__.py").write_text("raise AssertionError('registration ran')\n")
    (extension / "extension.json").write_text(
        json.dumps({"config_documents": {"state.json": "validate:check"}})
    )
    (extension / "validate.py").write_text(
        "import builtins\n"
        "from core.config_validation import JsonValidationReport\n"
        "from scout_managed_test_dependency import VERSION\n"
        "def check(path):\n"
        "    assert VERSION == 1 and not hasattr(builtins, 'extension_pth_ran')\n"
        "    return JsonValidationReport(path, True)\n"
    )
    document = data / "extension-data" / "example" / "state.json"
    document.parent.mkdir(parents=True)
    document.write_text("{}")

    reports = validate_extension_documents(data, [])

    [report] = [item for item in reports if item.file_path == document]
    assert report.ok
    assert str(site) not in sys.path


@pytest.mark.parametrize("invalid", ["incompatible", "integer", "nesting", "site_path"])
def test_activate_skips_invalid_managed_records(
    tmp_path: Path, monkeypatch, caplog, invalid: str
) -> None:
    executable = _runtime(tmp_path / "versions" / "rel_a", [{"name": "base", "version": "1"}])
    runtime = dependencies.runtime_dependencies(executable.parent.parent)
    base = tmp_path / "data" / "extension-dependencies" / runtime.fingerprint
    base.mkdir(parents=True)
    content = json.dumps(
        {
            "schema_version": 1,
            "compatibility": "b" * 64 if invalid == "incompatible" else runtime.fingerprint,
            "requirements": "example==1\n",
            "site_relative": "deps_one\x00/site" if invalid == "site_path" else "deps_one/site",
        }
    )
    if invalid == "integer":
        content = '{"schema_version":' + "9" * 5000 + "}"
    if invalid == "nesting":
        content = "[" * 4000 + "]" * 4000
    (base / "active.json").write_text(content, encoding="utf-8")
    paths = list(sys.path)
    before = paths.copy()
    monkeypatch.setattr(dependencies.sys, "executable", str(executable))
    monkeypatch.setattr(dependencies.sys, "path", paths)

    dependencies.activate(tmp_path / "data")

    assert paths == before
    assert "unavailable" in caplog.text


def test_source_checkout_mode_is_left_unchanged(tmp_path: Path, monkeypatch) -> None:
    executable = tmp_path / "python.exe"
    executable.write_text("", encoding="utf-8")
    paths = list(sys.path)
    monkeypatch.setattr(dependencies.sys, "executable", str(executable))
    monkeypatch.setattr(dependencies.sys, "path", paths)

    dependencies.activate(tmp_path / "data")

    assert paths == sys.path

"""worktree main coverage."""

from __future__ import annotations

import argparse
import json
import socket
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

from core.database import read_marker
from core.model_tasks import TaskModelService
from core.models.models import ModelRegistry
from core.providers.credentials import ProviderCredentialResolver
from core.providers.providers import ProviderRegistry
from core.sessions.store import SessionStore
from core.storage import StorageManager
from core.storage.layout import DATA_DIRECTORY_RELATIVE_PATHS
from core.utils.config import DEFAULT_PORT
from scripts import _worktree_context as worktree_context
from scripts import _worktree_ports as worktree_ports
from scripts import _worktree_records as worktree_records
from scripts import _worktree_removal as worktree_removal
from scripts import _worktree_seed as worktree_seed
from scripts import worktree as worktree_entry
from tests.scripts.worktree_helpers import MODULE_PATH, PROJECT_ROOT, _worktree_manager


def _patch_create_environment(monkeypatch, module, tmp_path: Path) -> None:
    """Point ``cmd_create`` at *tmp_path* so it never touches the real repository.

    ``PROJECT_ROOT`` also locates the Git common dir that holds the port
    allocation lock, so it is redirected along with the worktree and home dirs.
    """
    monkeypatch.setattr(module.context, "project_root", tmp_path)
    monkeypatch.setattr(module.context, "worktrees_dir", tmp_path / ".worktrees")
    monkeypatch.setattr(worktree_entry, "find_free_port", lambda _worktrees_dir: 8422)
    monkeypatch.setattr(worktree_context.shutil, "which", lambda _name: "npm")
    monkeypatch.setattr(worktree_context.Path, "home", staticmethod(lambda: tmp_path / "home"))
    monkeypatch.setattr(module.context, "data_root", tmp_path / "data")
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def test_worktree_source_uses_canonical_initializer_without_local_template() -> None:
    source = MODULE_PATH.read_text(encoding="utf-8")

    assert "initialize_data_directory" in source
    assert ".data-dir-base" not in source
    assert "OPENAI_API_KEY" not in source


@pytest.mark.parametrize("settings_port", [8455, True, False, 0, -1, 65_536])
def test_scan_used_ports_tolerates_non_object_marker_and_settings_json(tmp_path, settings_port):
    module = worktree_ports
    worktrees_dir = tmp_path / ".worktrees"
    worktrees_dir.mkdir(parents=True)

    non_object_marker_worktree = worktrees_dir / "non-object-marker"
    non_object_marker_worktree.mkdir()
    (non_object_marker_worktree / module.WORKTREE_FILE_NAME).write_text(
        json.dumps(["not", "an", "object"]),
        encoding="utf-8",
    )

    non_object_settings_data_dir = tmp_path / "non-object-settings"
    non_object_settings_data_dir.mkdir()
    (non_object_settings_data_dir / "settings.json").write_text(
        json.dumps(["not", "an", "object"]),
        encoding="utf-8",
    )
    non_object_settings_worktree = worktrees_dir / "non-object-settings-wt"
    non_object_settings_worktree.mkdir()
    (non_object_settings_worktree / module.WORKTREE_FILE_NAME).write_text(
        json.dumps({"data_dir": str(non_object_settings_data_dir)}),
        encoding="utf-8",
    )

    valid_data_dir = tmp_path / "valid-data"
    valid_data_dir.mkdir()
    (valid_data_dir / "settings.json").write_text(
        json.dumps({"server_port": settings_port}),
        encoding="utf-8",
    )
    valid_worktree = worktrees_dir / "valid"
    valid_worktree.mkdir()
    (valid_worktree / module.WORKTREE_FILE_NAME).write_text(
        json.dumps({"data_dir": str(valid_data_dir), "server_port": 8454}),
        encoding="utf-8",
    )

    recorded_worktree = worktrees_dir / "recorded"
    recorded_worktree.mkdir()
    (recorded_worktree / module.WORKTREE_FILE_NAME).write_text(
        json.dumps({"data_dir": str(tmp_path / "missing-data"), "server_port": 8456}),
        encoding="utf-8",
    )

    ports = module.scan_used_ports(worktrees_dir)

    assert ports == ({8454, 8455, 8456} if settings_port == 8455 else {8454, 8456})


def test_find_free_port_starts_after_main_dev_port(tmp_path, monkeypatch):
    module = worktree_ports
    monkeypatch.setattr(module, "scan_used_ports", lambda _worktrees_dir: set())
    monkeypatch.setattr(module, "is_port_bound", lambda _port: False)

    assert module.MAIN_DEV_PORT == DEFAULT_PORT + 1
    assert module.FIRST_WORKTREE_PORT == DEFAULT_PORT + 2
    assert module.find_free_port(tmp_path) == DEFAULT_PORT + 2
    assert module.find_free_port(tmp_path, start=DEFAULT_PORT + 1) == DEFAULT_PORT + 2


def test_run_command_defaults_to_project_root(monkeypatch):
    module = _worktree_manager()
    calls = []

    class FakeResult:
        returncode = 0
        stderr = ""
        stdout = ""

    def fake_run(command, *, capture_output, text, cwd, check):
        calls.append(
            {
                "command": command,
                "capture_output": capture_output,
                "text": text,
                "cwd": cwd,
                "check": check,
            }
        )
        return FakeResult()

    monkeypatch.setattr(worktree_context.subprocess, "run", fake_run)

    result = module.context.run_command(["git", "status"])

    assert result == (0, "")
    assert calls == [
        {
            "command": ["git", "status"],
            "capture_output": True,
            "text": True,
            "cwd": module.context.project_root,
            "check": False,
        }
    ]
    FakeResult.returncode = 1
    FakeResult.stdout = "service stop failed\n"
    assert module.context.run_command(["python", "test-env.py", "stop"]) == (
        1,
        "service stop failed",
    )


@pytest.mark.parametrize("name", ["../outside", "dev", "DEV", "dEv.", "task.", "CON", "aux.txt"])
def test_cmd_create_rejects_unsafe_name(tmp_path, monkeypatch, name):
    module = _worktree_manager()
    monkeypatch.setattr(module.context, "worktrees_dir", tmp_path / ".worktrees")

    commands = []

    def fake_run_command(command, *, cwd=None):
        commands.append(command)
        return 0, ""

    monkeypatch.setattr(module.context, "run_command", fake_run_command)

    result = module.create(argparse.Namespace(name=name, from_branch=None))

    assert result == 1
    assert commands == []


_LOCKED_PACKAGES = {
    "": {"name": "vbot-webui"},
    "node_modules/vite": {"version": "8.0.0", "dev": True},
    "node_modules/@rolldown/binding-darwin-x64": {"version": "1.0.0", "optional": True},
}


def _write_webui_lock(webui_path: Path, packages: dict[str, dict[str, object]]) -> None:
    webui_path.mkdir(parents=True, exist_ok=True)
    (webui_path / "package-lock.json").write_text(
        json.dumps({"lockfileVersion": 3, "packages": packages}), encoding="utf-8"
    )


def _write_installed_packages(webui_path: Path, packages: dict[str, dict[str, object]]) -> None:
    """Write a primary checkout's node_modules whose npm record lists *packages*."""
    node_modules = webui_path / "node_modules"
    (node_modules / "vite").mkdir(parents=True)
    (node_modules / "vite" / "package.json").write_text("{}", encoding="utf-8")
    (node_modules / ".vite" / "vitest").mkdir(parents=True)
    (node_modules / ".package-lock.json").write_text(
        json.dumps({"lockfileVersion": 3, "packages": packages}), encoding="utf-8"
    )


def test_cmd_create_installs_webui_packages_without_building(tmp_path, monkeypatch):
    module = _worktree_manager()

    name = "fresh-worktree"
    worktrees_dir = tmp_path / ".worktrees"
    worktree_path = worktrees_dir / name
    webui_path = worktree_path / "webui"

    _patch_create_environment(monkeypatch, module, tmp_path)

    commands: list[tuple[list[str], Path | None]] = []

    def fake_run_command(command, *, cwd=None):
        commands.append((command, cwd))
        if command[:3] == ["git", "worktree", "add"]:
            webui_path.mkdir(parents=True, exist_ok=True)
        return 0, ""

    monkeypatch.setattr(module.context, "run_command", fake_run_command)

    result = module.create(argparse.Namespace(name=name, from_branch="main"))

    assert result == 0
    # Without packages to copy from the primary checkout, npm installs them;
    # the WebUI build is left to `test-env.py start`.
    assert commands[-1] == (["npm", "install"], webui_path)
    assert ["npm", "run", "build"] not in [command for command, _cwd in commands]
    assert not (worktree_path / ".vorch" / "WORKTREE.md").exists()
    # The port allocation lock lands in the scratch repository, not the real one.
    assert (tmp_path / ".git" / worktree_context.PORT_ALLOCATION_LOCK_NAME).is_file()


def test_cmd_create_copies_primary_webui_packages_and_native_resources(tmp_path, monkeypatch):
    module = _worktree_manager()

    name = "seeded-packages"
    worktree_path = tmp_path / ".worktrees" / name
    webui_path = worktree_path / "webui"

    _patch_create_environment(monkeypatch, module, tmp_path)
    _write_installed_packages(
        tmp_path / "webui",
        {key: value for key, value in _LOCKED_PACKAGES.items() if key and "darwin" not in key},
    )
    primary_search_engine = tmp_path / "resources" / "native" / "ripgrep" / "rg.exe"
    primary_search_engine.parent.mkdir(parents=True)
    primary_search_engine.write_bytes(b"verified engine")
    cache = tmp_path / ".mypy_cache"
    version = f"{sys.version_info.major}.{sys.version_info.minor}"
    other = "linux" if sys.platform == "win32" else "win32"
    for subdir in (cache / version, cache / other / version, cache / "old"):
        subdir.mkdir(parents=True)
        (subdir / "cache.db").write_bytes(b"data")

    commands: list[tuple[list[str], Path | None]] = []

    def fake_run_command(command, *, cwd=None):
        commands.append((command, cwd))
        if command[:3] == ["git", "worktree", "add"]:
            _write_webui_lock(webui_path, _LOCKED_PACKAGES)
        return 0, ""

    monkeypatch.setattr(module.context, "run_command", fake_run_command)

    assert module.create(argparse.Namespace(name=name, from_branch="main")) == 0

    assert not [command for command, _cwd in commands if command[0] == "npm"]
    assert (webui_path / "node_modules" / "vite" / "package.json").is_file()
    # Vite's and Vitest's caches belong to the primary checkout.
    assert not (webui_path / "node_modules" / ".vite").exists()
    # The search engine provisioner then verifies the copy instead of downloading.
    assert (worktree_path / "resources" / "native" / "ripgrep" / "rg.exe").read_bytes() == (
        b"verified engine"
    )
    seeded = worktree_path / ".mypy_cache"
    assert (seeded / version / "cache.db").read_bytes() == b"data"
    assert (seeded / other / version / "cache.db").read_bytes() == b"data"
    assert not (seeded / "old").exists()
    (cache / version / "cache.db-wal").touch()
    landing = tmp_path / "landing"
    landing.mkdir()
    assert worktree_seed.seed_type_check_cache(tmp_path, landing)
    assert not (landing / ".mypy_cache" / version).exists()


@pytest.mark.parametrize(
    ("installed", "seeded"),
    [
        pytest.param({"node_modules/vite": {"version": "8.0.0", "dev": True}}, True, id="match"),
        # Which installations differ from the lock: test_commit_check.py, whose
        # stale-package refusal shares the comparison.
        pytest.param(
            {"node_modules/vite": {"version": "8.0.1", "dev": True}}, False, id="other-version"
        ),
    ],
)
def test_seed_webui_packages_copies_only_a_tree_matching_the_worktree_lock(
    tmp_path, installed, seeded
):
    primary = tmp_path / "primary"
    worktree = tmp_path / "worktree"
    _write_installed_packages(primary / "webui", installed)
    _write_webui_lock(worktree / "webui", _LOCKED_PACKAGES)

    assert worktree_seed.seed_webui_packages(primary, worktree) is seeded
    assert (worktree / "webui" / "node_modules").exists() is seeded


@pytest.mark.parametrize(
    ("from_branch", "expected_branch"),
    [(None, "fresh-worktree"), ("main", "main"), ("tag-only", None)],
)
def test_cmd_create_reports_branch_in_output(
    tmp_path, monkeypatch, capsys, from_branch, expected_branch
):
    module = _worktree_manager()

    name = "fresh-worktree"
    worktrees_dir = tmp_path / ".worktrees"
    worktree_path = worktrees_dir / name
    webui_path = worktree_path / "webui"

    _patch_create_environment(monkeypatch, module, tmp_path)

    def fake_run_command(command, *, cwd=None):
        if command[:2] == ["git", "show-ref"]:
            return int(command[-1] != "refs/heads/main"), ""
        if command[:3] == ["git", "rev-parse", "--verify"]:
            return 1, ""
        if command[:3] == ["git", "worktree", "add"]:
            webui_path.mkdir(parents=True, exist_ok=True)
        return 0, ""

    monkeypatch.setattr(module.context, "run_command", fake_run_command)

    result = module.create(argparse.Namespace(name=name, from_branch=from_branch))

    if expected_branch is None:
        assert result == 1
        assert not worktree_path.exists()
        return
    assert result == 0
    assert f"branch: {expected_branch}" in capsys.readouterr().out


def test_cmd_create_initializes_canonical_data_dir_without_agent(tmp_path, monkeypatch):
    module = _worktree_manager()

    name = "seeded-worktree"
    worktrees_dir = tmp_path / ".worktrees"
    worktree_path = worktrees_dir / name
    webui_path = worktree_path / "webui"
    data_dir = tmp_path / "data" / name

    _patch_create_environment(monkeypatch, module, tmp_path)

    def fake_run_command(command, *, cwd=None):
        if command[:3] == ["git", "worktree", "add"]:
            webui_path.mkdir(parents=True, exist_ok=True)
        return 0, ""

    monkeypatch.setattr(module.context, "run_command", fake_run_command)

    result = module.create(argparse.Namespace(name=name, from_branch="main"))

    assert result == 0
    # A worktree's data directory starts without credentials.
    assert not (data_dir / ".env").exists()
    assert not (data_dir / "secrets.json").exists()
    expected_settings = json.loads(
        (PROJECT_ROOT / "scripts" / "fake-provider-settings.json").read_text(encoding="utf-8")
    )
    expected_settings["providers"]["custom"]["fake"]["base_url"] = "http://127.0.0.1:18422/v1"
    expected_settings["server_port"] = 8422
    assert json.loads((data_dir / "settings.json").read_text(encoding="utf-8")) == expected_settings
    bootstrap_marker = read_marker(data_dir)
    assert bootstrap_marker is not None
    assert bootstrap_marker.databases == {}
    session_store = SessionStore(data_dir / "sessions.db")
    session_store.close()
    ready_marker = read_marker(data_dir)
    assert ready_marker is not None
    assert set(ready_marker.databases) == {"sessions"}
    assert ready_marker.databases["sessions"].format_generation == 1
    assert all((data_dir / path).is_dir() for path in DATA_DIRECTORY_RELATIVE_PATHS)
    assert not (data_dir / "agents" / "main").exists()
    marker = json.loads(
        (worktree_path / worktree_records.WORKTREE_FILE_NAME).read_text(encoding="utf-8")
    )
    assert module.removal.owns_data_dir(worktree_path, data_dir, marker)
    # The marker keeps the port, so a later delete stops the right server even
    # when the settings lose it.
    assert marker["server_port"] == 8422

    # Successful creation claims precisely this root, so ordinary cleanup removes it.
    monkeypatch.setattr(worktree_records, "_read_worktree_registrations", lambda repo: {})
    monkeypatch.setattr(module.removal, "stop_worktree_services", lambda *_args: None)
    monkeypatch.setattr(module.removal, "_terminate_worktree_processes", lambda _path: [])
    assert module.removal.delete(argparse.Namespace(name=name, force=True)) == 0
    assert not data_dir.exists()


def test_cmd_create_holds_port_lock_until_marker_and_settings_are_durable(tmp_path, monkeypatch):
    module = _worktree_manager()
    name = "locked-allocation"
    worktrees_dir = tmp_path / ".worktrees"
    worktree_path = worktrees_dir / name
    webui_path = worktree_path / "webui"
    data_dir = tmp_path / "data" / name
    observed = []

    _patch_create_environment(monkeypatch, module, tmp_path)

    @contextmanager
    def recording_lock():
        observed.append("entered")
        yield
        assert (
            json.loads((data_dir / "settings.json").read_text(encoding="utf-8"))["server_port"]
            == 8422
        )
        assert (worktree_path / worktree_records.WORKTREE_FILE_NAME).is_file()
        observed.append("released")

    def fake_run_command(command, *, cwd=None):
        if command[:3] == ["git", "worktree", "add"]:
            webui_path.mkdir(parents=True, exist_ok=True)
        return 0, ""

    monkeypatch.setattr(module.context, "port_allocation_lock", recording_lock)
    monkeypatch.setattr(module.context, "run_command", fake_run_command)

    assert module.create(argparse.Namespace(name=name, from_branch="main")) == 0
    assert observed == ["entered", "released"]


def test_find_free_port_skips_server_when_paired_provider_port_is_bound(tmp_path, monkeypatch):
    module = worktree_ports
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        assert module.is_port_bound(reserved.getsockname()[1])
    monkeypatch.setattr(module, "scan_used_ports", lambda _worktrees_dir: set())
    monkeypatch.setattr(
        module,
        "is_port_bound",
        lambda port: port == module.FIRST_WORKTREE_PORT + module.FAKE_PROVIDER_PORT_OFFSET,
    )

    assert module.find_free_port(tmp_path) == module.FIRST_WORKTREE_PORT + 1


def test_seed_worktree_settings_preserves_existing_user_values(tmp_path):
    module = _worktree_manager()
    settings_path = tmp_path / "settings.json"
    settings_path.write_text(
        json.dumps(
            {
                "defaults": {"agent": {"model": "existing/model::connection"}},
                "providers": {"custom": {"private": {"name": "Private"}}},
            }
        ),
        encoding="utf-8",
    )

    module.seed_worktree_settings(settings_path, server_port=8422)

    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    assert settings["server_port"] == 8422
    assert settings["defaults"]["agent"]["model"] == "existing/model::connection"
    assert settings["defaults"]["agent"]["fallback_models"] == ["fake/e2e-fallback::default"]
    assert settings["providers"]["custom"]["private"] == {"name": "Private"}
    assert settings["providers"]["custom"]["fake"]["base_url"] == ("http://127.0.0.1:18422/v1")


def test_seeded_task_model_options_validate_against_loaded_option_schemas(tmp_path):
    """Saving seeded Specialized Models must not fail on an untouched fixture option."""

    module = _worktree_manager()
    resources_path = PROJECT_ROOT / "resources"
    storage = StorageManager(tmp_path, resources_dir=resources_path)
    module.seed_worktree_settings(storage.settings_path, server_port=8422)
    custom_providers = storage.load_custom_providers_settings()
    providers = ProviderRegistry.load(resources_path, custom_providers=custom_providers)
    model_tasks = TaskModelService(
        providers,
        ModelRegistry.load(
            resources_path,
            runtime_models_dir=storage.layout.models,
            custom_providers=custom_providers,
        ),
        ProviderCredentialResolver(providers, process_env={}),
        storage,
    )
    fixture = json.loads(
        (PROJECT_ROOT / "scripts" / "fake-provider-settings.json").read_text(encoding="utf-8")
    )

    bindings = storage.load_model_task_settings()

    assert set(bindings) == set(fixture["model_tasks"])
    for task_type, binding in bindings.items():
        # The same complete-binding check Settings runs when any option changes.
        model_tasks.validate_binding(task_type, binding)


def test_seed_worktree_settings_reads_fixture_from_running_checkout(tmp_path, monkeypatch):
    module = _worktree_manager()
    fixture_relative = Path("scripts") / "fake-provider-settings.json"
    fixture = json.loads((PROJECT_ROOT / fixture_relative).read_text(encoding="utf-8"))

    def write_checkout(root: Path, model: str) -> None:
        variant = json.loads(json.dumps(fixture))
        variant["defaults"]["agent"]["model"] = model
        (root / fixture_relative).parent.mkdir(parents=True)
        (root / fixture_relative).write_text(json.dumps(variant), encoding="utf-8")

    # A worktree runs its own script while PROJECT_ROOT names the main repository.
    script_checkout = tmp_path / "worktree-checkout"
    main_repository = tmp_path / "main-repository"
    write_checkout(script_checkout, "fake/from-running-checkout::default")
    write_checkout(main_repository, "fake/from-main-repository::default")
    monkeypatch.setattr(module.context, "checkout_root", script_checkout)
    monkeypatch.setattr(module.context, "project_root", main_repository)
    settings_path = tmp_path / "data" / "settings.json"

    module.seed_worktree_settings(settings_path, server_port=8422)

    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    assert settings["defaults"]["agent"]["model"] == "fake/from-running-checkout::default"


@pytest.mark.parametrize("failure", ["fixture", "install"])
def test_cmd_create_cleans_up_worktree_data_dir_and_branch_after_setup_failure(
    tmp_path, monkeypatch, failure
):
    module = _worktree_manager()

    name = "failing-worktree"
    worktrees_dir = tmp_path / ".worktrees"
    worktree_path = worktrees_dir / name
    webui_path = worktree_path / "webui"
    data_dir = tmp_path / "data" / name

    _patch_create_environment(monkeypatch, module, tmp_path)

    if failure == "fixture":
        fixture_path = tmp_path / "invalid.json"
        fixture_path.write_text("{}", encoding="utf-8")
        monkeypatch.setattr(worktree_entry, "FAKE_PROVIDER_SETTINGS_RELATIVE_PATH", fixture_path)
    commands = []

    def fake_run_command(command, *, cwd=None):
        commands.append((command, cwd))
        if command[:3] == ["git", "rev-parse", "--verify"]:
            return 1, ""
        if command[:3] == ["git", "worktree", "add"]:
            webui_path.mkdir(parents=True, exist_ok=True)
            return 0, ""
        if command == ["npm", "install"]:
            return 1, "install failed"
        return 0, ""

    monkeypatch.setattr(module.context, "run_command", fake_run_command)

    result = module.create(argparse.Namespace(name=name, from_branch=None))

    assert result == 1
    assert ((["npm", "install"], webui_path) in commands) == (failure == "install")
    assert (["git", "worktree", "remove", "--force", str(worktree_path)], None) in commands
    assert (["git", "branch", "-D", name], None) in commands
    assert not data_dir.exists()


def test_cmd_create_refuses_preexisting_data_dir_before_creating_worktree(tmp_path, monkeypatch):
    module = _worktree_manager()

    name = "preexisting-data"
    worktrees_dir = tmp_path / ".worktrees"
    worktree_path = worktrees_dir / name
    data_dir = tmp_path / "data" / name
    data_dir.mkdir(parents=True)
    settings = data_dir / "settings.json"
    settings.write_text('{"server_port": 8421}', encoding="utf-8")

    _patch_create_environment(monkeypatch, module, tmp_path)

    commands = []

    def fake_run_command(command, *, cwd=None):
        commands.append((command, cwd))
        return 0, ""

    removed_paths = []

    def fake_rmtree(path, ignore_errors):
        removed_paths.append((Path(path), ignore_errors))

    monkeypatch.setattr(module.context, "run_command", fake_run_command)
    monkeypatch.setattr(worktree_context.shutil, "rmtree", fake_rmtree)

    result = module.create(argparse.Namespace(name=name, from_branch=None))

    assert result == 1
    assert commands == []
    assert removed_paths == []
    assert not worktree_path.exists()
    assert list(data_dir.iterdir()) == [settings]
    assert settings.read_text(encoding="utf-8") == '{"server_port": 8421}'


def test_iter_worktree_entries_lists_marker_backed_worktrees(tmp_path, monkeypatch):
    module = _worktree_manager()
    worktrees_dir = tmp_path / ".worktrees"
    monkeypatch.setattr(
        worktree_records,
        "_read_worktree_registrations",
        lambda repo: {
            worktrees_dir / name: f"{name}-branch" for name in ("alpha", "beta", "gamma")
        },
    )

    first_data_dir = tmp_path / "data" / "alpha"
    first_data_dir.mkdir(parents=True)
    (first_data_dir / "settings.json").write_text(
        json.dumps({"server_port": 8421}),
        encoding="utf-8",
    )
    first_worktree = worktrees_dir / "alpha"
    first_worktree.mkdir(parents=True)
    (first_worktree / worktree_records.WORKTREE_FILE_NAME).write_text(
        json.dumps({"data_dir": str(first_data_dir), "managed_branch": True}),
        encoding="utf-8",
    )

    second_worktree = worktrees_dir / "beta"
    second_worktree.mkdir()
    (second_worktree / worktree_records.WORKTREE_FILE_NAME).write_text(
        json.dumps({"data_dir": str(tmp_path / "missing"), "managed_branch": False}),
        encoding="utf-8",
    )

    recorded_worktree = worktrees_dir / "gamma"
    recorded_worktree.mkdir()
    (recorded_worktree / worktree_records.WORKTREE_FILE_NAME).write_text(
        json.dumps(
            {"data_dir": str(tmp_path / "gone-data"), "managed_branch": True, "server_port": 8424}
        ),
        encoding="utf-8",
    )

    ignored_worktree = worktrees_dir / "no-marker"
    ignored_worktree.mkdir()

    trash_worktree = worktrees_dir / f"{worktree_removal.TRASH_DIR_PREFIX}gone-123"
    trash_worktree.mkdir()
    (trash_worktree / worktree_records.WORKTREE_FILE_NAME).write_text(
        json.dumps({"data_dir": str(tmp_path / "gone"), "managed_branch": True}),
        encoding="utf-8",
    )

    entries = module.iter_worktree_entries(worktrees_dir)

    assert entries == [
        {
            "name": "alpha",
            "path": first_worktree,
            "branch": "alpha-branch",
            "data-dir": str(first_data_dir),
            "port": 8421,
            "managed-branch": "true",
        },
        {
            "name": "beta",
            "path": second_worktree,
            "branch": "beta-branch",
            "data-dir": str(tmp_path / "missing"),
            "port": "unknown",
            "managed-branch": "false",
        },
        {
            "name": "gamma",
            "path": recorded_worktree,
            "branch": "gamma-branch",
            "data-dir": str(tmp_path / "gone-data"),
            "port": 8424,
            "managed-branch": "true",
        },
    ]


def test_list_uncommitted_paths_returns_porcelain_lines(monkeypatch):

    class FakeResult:
        returncode = 0
        stdout = " M webui/src/App.svelte\n?? docs/plans/task.md\n\n"

    calls = []

    def fake_run(command, *, capture_output, text, check):
        calls.append(command)
        return FakeResult()

    monkeypatch.setattr(worktree_context.subprocess, "run", fake_run)

    lines = worktree_records._list_uncommitted_paths(Path("C:/repo/.worktrees/task"))

    assert lines == [" M webui/src/App.svelte", "?? docs/plans/task.md"]
    assert calls == [
        [
            "git",
            "-C",
            str(Path("C:/repo/.worktrees/task")),
            "status",
            "--porcelain",
            "--untracked-files=normal",
        ]
    ]

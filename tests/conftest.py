"""Shared pytest fixtures and global test isolation."""

from __future__ import annotations

import asyncio
import contextlib
import faulthandler
import hashlib
import itertools
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Mapping
from pathlib import Path, PurePath
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, TextIO

import pytest

from core.utils import config, tokens
from tests import cpu_pool
from tests.session_store_support import empty_session_store_template

if TYPE_CHECKING:
    from core.models.models import Model

_CRASH_LOG = pytest.StashKey[TextIO]()
_TEST_SHARD = pytest.StashKey[tuple[int, int]]()


@pytest.hookimpl(trylast=True)
def pytest_sessionstart(session: pytest.Session) -> None:
    """Keep native crash traces after xdist loses a worker and its captured output."""
    directory = os.environ.get("VBOT_TEST_CRASH_LOG_DIR")
    if directory is None:
        return
    root = Path(directory).resolve()
    root.mkdir(parents=True, exist_ok=True)
    stream = (root / f"python-{os.getpid()}.log").open("w", encoding="utf-8")
    session.config.stash[_CRASH_LOG] = stream
    faulthandler.enable(file=stream, all_threads=True)


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_protocol(item: pytest.Item) -> None:
    # Tests of application crash logging can replace the process-wide handler.
    # Reinstall ours before the next test, outside that test's monkeypatches.
    stream = item.config.stash.get(_CRASH_LOG, None)
    if stream is not None:
        faulthandler.enable(file=stream, all_threads=True)


@pytest.hookimpl(tryfirst=True)
def pytest_unconfigure(config: pytest.Config) -> None:
    stream = config.stash.get(_CRASH_LOG, None)
    if stream is not None:
        faulthandler.disable()
        stream.close()
        path = Path(stream.name)
        if path.stat().st_size == 0:
            path.unlink()


# Tests run git in temporary repositories. Started from a git hook, pytest inherits
# variables such as GIT_DIR and GIT_INDEX_FILE that would point those git calls at
# the committing repository.
if any(name.startswith("GIT_") for name in os.environ):
    with contextlib.suppress(OSError):
        local_git_variables = subprocess.run(
            ["git", "rev-parse", "--local-env-vars"], capture_output=True, text=True, check=False
        ).stdout.split()
        for name in local_git_variables:
            os.environ.pop(name, None)


def _primary_checkout(checkout: Path) -> Path:
    """Return the primary checkout of a linked worktree, else ``checkout`` itself."""
    dot_git = checkout / ".git"
    if not dot_git.is_file():
        return checkout
    git_dir = Path(dot_git.read_text(encoding="utf-8").removeprefix("gitdir:").strip())
    # A linked worktree's Git directory is <primary>/.git/worktrees/<name>.
    return (checkout / git_dir).resolve().parents[2]


# On Windows, temporary files stay out of the user profile, where antivirus
# scanning slows every write: they go to <repo>-data/.tmp beside the primary
# checkout, with the development data directories (scripts/README-worktree.md).
# Outside the repository, test Git repositories and ignore rules stay their own.
# TMP and TEMP carry the location to worker and other child processes.
if os.name == "nt":
    _primary = _primary_checkout(Path(__file__).resolve().parents[1])
    _temp_root = _primary.parent / f"{_primary.name}-data" / ".tmp"
    _temp_root.mkdir(parents=True, exist_ok=True)
    os.environ["TMP"] = os.environ["TEMP"] = str(_temp_root)
    os.environ.pop("TMPDIR", None)
    tempfile.tempdir = str(_temp_root)


_TEMP_NUMBERS = itertools.count()


@pytest.fixture
def tmp_path(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Keep pytest's private worker root without rescanning every sibling for a suffix."""
    if request.config.getini("tmp_path_retention_policy") != "all":
        # Let pytest handle per-test cleanup when the configured policy requires it.
        path: Path = request.getfixturevalue("tmp_path")
        return path
    label = re.sub(r"\W", "_", request.node.name[:24])
    return tmp_path_factory.mktemp(f"{label}_{next(_TEMP_NUMBERS)}", numbered=False)


@pytest.fixture(scope="session")
def _home_root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("homes")


_HOME_NUMBERS = itertools.count()


@pytest.fixture(autouse=True)
def _test_environment(
    _home_root: Path, request: pytest.FixtureRequest, _no_disk_syncs: None
) -> Iterator[pytest.MonkeyPatch]:
    """Give every test an empty home directory of its own.

    ``Path.home()`` and ``~`` read HOME on POSIX and USERPROFILE on Windows,
    so no test reads or writes the real home: its ``~/.vbot`` data, Secret
    Store key files, or Git configuration. Tests reach the directory through
    ``Path.home()``. The checkout's own ``.vbot-worktree`` marker names its
    development data directory by absolute path, so the default data directory
    ignores it and falls back to the isolated ``~/.vbot``.
    """
    home = _home_root / str(next(_HOME_NUMBERS))
    home.mkdir()
    # The test's monkeypatch.undo() must never expose the real home or remove
    # the Runtime and Session store guards in the middle of a test.
    with pytest.MonkeyPatch.context() as patch:
        for name in tuple(os.environ):
            if name.startswith("VBOT_RUN_"):
                patch.delenv(name)
        patch.setenv("HOME", str(home))
        patch.setenv("USERPROFILE", str(home))
        checkout_marker = config._WORKTREE_FILE
        find_cwd_marker = config._find_worktree_file_from_cwd
        patch.setattr(config, "_WORKTREE_FILE", home / ".vbot-worktree")
        patch.setattr(
            config,
            "_find_worktree_file_from_cwd",
            lambda: None if (marker := find_cwd_marker()) == checkout_marker else marker,
        )
        patch.delenv("XDG_CONFIG_HOME", raising=False)
        patch.delenv("VBOT_SECRET_KEY_FILE", raising=False)
        if request.node.get_closest_marker("durable") is not None:
            patch.setattr("core.database.database.SYNCHRONOUS_OVERRIDE", None)
            patch.setattr(os, "fsync", _REAL_FSYNC)
        yield patch


_REAL_FSYNC = os.fsync


def _skip_fsync(_descriptor: int) -> None:
    """Stand in for ``os.fsync``: written data stays visible within the process."""


@pytest.fixture(scope="session", autouse=True)
def _no_disk_syncs() -> Iterator[None]:
    """Skip the disk syncs that protect data only against power loss and OS crashes.

    Kernel databases sync SQLite commits, and atomic file writes fsync before
    they publish. The data is visible within the process either way, and the
    syncs cost most of the time of storage-heavy tests. For the whole session,
    so that databases of module- and session-scoped fixtures are covered too,
    the kernel opens every database with ``synchronous=OFF`` and
    ``os.fsync`` does nothing. ``os.fsync`` is patched process-wide because
    many modules call it through ``os``. A test marked ``durable`` gets the
    production syncs back.
    """
    import core.database.database as database_kernel

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(database_kernel, "SYNCHRONOUS_OVERRIDE", "OFF")
        patch.setattr(os, "fsync", _skip_fsync)
        yield


@pytest.fixture(scope="session", autouse=True)
def _warm_token_estimation_encoding() -> None:
    """Load the token estimation encoding once per worker, before the first test.

    Production loads it on a background thread and counts with the character
    fallback until then, so a test whose counts straddle that load sees two
    counts for the same text (a Status snapshot one token off its in-memory
    facts, a request preview that changes between two calls). Loaded up front,
    every test counts with the real encoding. CI and the push workflow prepare
    tiktoken's cache, so this reads it from disk (about 0.3 s).
    """
    tokens._estimation_encoding()


@pytest.fixture(scope="session")
def current_session_store_template() -> Path:
    """Build one empty current-format store per test worker."""
    return empty_session_store_template()


@pytest.fixture
def current_format_data_directory(tmp_path: Path, current_session_store_template: Path) -> None:
    """Clone an empty current-format store for tests that consume Sessions."""
    shutil.copy2(current_session_store_template / "data-store.json", tmp_path)
    shutil.copy2(current_session_store_template / "sessions.db", tmp_path)


def _vbot_loggers() -> Iterator[tuple[str, logging.Logger]]:
    # A background thread can register a logger during iteration.
    for name, logger in logging.Logger.manager.loggerDict.copy().items():
        if (name == "vbot" or name.startswith("vbot.")) and isinstance(logger, logging.Logger):
            yield name, logger


def _managed_root_handlers() -> list[logging.Handler]:
    return [
        handler
        for handler in logging.getLogger().handlers
        if getattr(handler, "_vbot_managed_handler", None) is not None
    ]


def _restore_vbot_loggers() -> Iterator[None]:
    """Keep ``vbot`` logger configuration isolated across tests.

    ``LogManager`` configures the ``vbot`` namespace for production: it sets the
    configured level (``INFO`` by default) on ``vbot`` and on every child logger
    it hands out, disables ``vbot`` propagation, attaches its handlers, and adds
    a router for other libraries' warnings to the root logger.
    ``LogManager.close()`` detaches handlers and restores propagation but keeps
    the child levels, and tests that start a ``Runtime`` without closing it leak
    all of it process-wide. A leaked ``vbot`` level lets later ``caplog`` tests
    capture records their default ``WARNING`` threshold should filter; leaked
    propagation hides ``vbot.*`` records from ``caplog`` entirely, and leaked
    handlers keep writing into earlier tests' log files and streams.

    Snapshot level, propagation, ``disabled`` and handlers of every existing
    ``vbot``/``vbot.*`` logger before each test and restore them afterwards.
    Loggers first created during the test return to the pristine default state
    because the ``logging`` module cannot forget a created logger. Managed root
    handlers are restored the same way; the root's other handlers belong to
    pytest, which swaps them per test phase.
    """
    # Most loggers are pristine. They need no saved object or new handler list.
    snapshot = {
        name: (logger.level, logger.propagate, logger.disabled, tuple(logger.handlers))
        for name, logger in _vbot_loggers()
        if logger.level or not logger.propagate or logger.disabled or logger.handlers
    }
    managed_root_handlers = _managed_root_handlers()
    yield
    for name, logger in _vbot_loggers():
        level, propagate, disabled, handlers = snapshot.get(name, (logging.NOTSET, True, False, ()))
        if logger.level != level:
            logger.setLevel(level)  # Also clears the effective-level cache.
        logger.propagate = propagate
        logger.disabled = disabled
        if logger.handlers or handlers:
            logger.handlers = list(handlers)
    root = logging.getLogger()
    for handler in _managed_root_handlers():
        if handler not in managed_root_handlers:
            root.removeHandler(handler)
    for handler in managed_root_handlers:
        if handler not in root.handlers:
            root.addHandler(handler)


@pytest.fixture(scope="module")
def isolated_module_loggers() -> Iterator[None]:
    """Also restore the levels set by a Runtime that outlives an individual test."""
    yield from _restore_vbot_loggers()


@pytest.fixture(autouse=True)
def _isolate_vbot_loggers() -> Iterator[None]:
    yield from _restore_vbot_loggers()


@pytest.fixture(autouse=True)
def _close_test_session_stores(
    _isolate_vbot_loggers: None, _test_environment: pytest.MonkeyPatch
) -> Iterator[None]:
    """Close test-owned stores that would otherwise leave a search worker alive."""
    from core.sessions.store import SessionStore

    initialize = SessionStore.__init__

    def close(store: SessionStore) -> None:
        if not store.database.is_closed():
            store.close()

    # Higher-scoped fixtures create their stores before this function fixture.
    # Retain only stores opened in the test's own scope and close them in reverse.
    with contextlib.ExitStack() as stores:

        def tracked_init(store: SessionStore, *args: Any, **kwargs: Any) -> None:
            initialize(store, *args, **kwargs)
            stores.callback(close, store)

        _test_environment.setattr(SessionStore, "__init__", tracked_init)
        yield


@pytest.fixture(autouse=True)
def _require_loop_started_runtimes_closed(
    _test_environment: pytest.MonkeyPatch, _close_test_session_stores: None
) -> Iterator[None]:
    """Fail a test that leaves a ``Runtime`` started inside an Event Loop running.

    Such a ``Runtime`` leaves periodic service tasks, such as the performance
    Event Loop monitor, on the session-scoped test Event Loop, where they keep
    running during later tests on the same worker. Close it with ``await
    runtime.aclose()`` before the test ends. A Runtime whose shutdown withdrew
    readiness but left the performance monitor running, or a canonical database
    its start opened still open, counts as still running.

    Only an already imported ``Runtime`` class is guarded, which covers every
    test module that imports ``Runtime`` at module level.
    """
    runtime_module = sys.modules.get("core.runtime.runtime")
    if runtime_module is None:
        yield
        return
    runtime_class = runtime_module.Runtime
    original_start = runtime_class.start
    original_start_async = runtime_class.start_async
    started: list[tuple[Any, Any, tuple[Any, ...]]] = []

    def start(runtime: Any, *, defer_background: bool = False) -> None:
        original_start(runtime, defer_background=defer_background)
        if _event_loop_running():
            started.append((runtime, runtime.performance, runtime.canonical_databases()))

    async def start_async(runtime: Any, *, defer_background: bool = False) -> None:
        await original_start_async(runtime, defer_background=defer_background)
        started.append((runtime, runtime.performance, runtime.canonical_databases()))

    _test_environment.setattr(runtime_class, "start", start)
    _test_environment.setattr(runtime_class, "start_async", start_async)
    yield
    leaked = {
        id(runtime)
        for runtime, performance, databases in started
        if runtime._started
        or performance.monitoring
        or not all(database.is_closed() for database in databases)
    }
    if leaked:
        pytest.fail(
            f"{len(leaked)} Runtime(s) started inside the Event Loop are still running; "
            "await runtime.aclose() before the test ends",
            pytrace=False,
        )


def _selected_shard() -> tuple[int, int] | None:
    """Return ``(index, count)`` from ``VBOT_TEST_SHARD=<index>/<count>``, 1-based."""
    raw = os.environ.get("VBOT_TEST_SHARD", "").strip()
    if not raw:
        return None
    index_text, _, count_text = raw.partition("/")
    try:
        index, count = int(index_text), int(count_text)
    except ValueError:
        raise pytest.UsageError(f"VBOT_TEST_SHARD must be <index>/<count>, got {raw!r}") from None
    if not 1 <= index <= count:
        raise pytest.UsageError(f"VBOT_TEST_SHARD index must be within 1..{count}, got {raw!r}")
    return index, count


def in_shard(path: PurePath, root: PurePath, index: int, count: int) -> bool:
    """Assign a whole test file to a stable shard using its checkout-relative path."""
    if path.is_relative_to(root):
        path = path.relative_to(root)
    # Windows accepts a different spelling of the case in an explicit path.
    digest = hashlib.sha256(path.as_posix().casefold().encode("utf-8")).digest()
    return int.from_bytes(digest[:8]) % count == index - 1


def pytest_xdist_auto_num_workers(config: pytest.Config) -> int | None:
    return cpu_pool.auto_workers()


# First, so that pytest-xdist starts only the workers the pool grants.
@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    shard = _selected_shard()
    if shard is not None:
        config.stash[_TEST_SHARD] = shard
    cpu_pool.claim(config)


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    """Skip other shards' Python files before importing them."""
    shard = config.stash.get(_TEST_SHARD, None)
    if (
        shard is not None
        and collection_path.suffix == ".py"
        and not in_shard(collection_path, config.rootpath, *shard)
    ):
        return True
    return None


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Apply the same shard to explicit paths and collectors that still yield items."""
    shard = config.stash.get(_TEST_SHARD, None)
    if shard is None:
        return
    selected: list[pytest.Item] = []
    deselected: list[pytest.Item] = []
    for item in items:
        target = selected if in_shard(item.path, config.rootpath, *shard) else deselected
        target.append(item)
    if deselected:
        config.hook.pytest_deselected(items=deselected)
    items[:] = selected


def _event_loop_running() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


_RESOURCES = Path(__file__).resolve().parents[1] / "resources"


@pytest.fixture(scope="session")
def _bundled_models() -> dict[tuple[str, str], Model]:
    """Assemble the checkout's immutable Model records once per worker."""
    from core.models.models import ModelRegistry
    from core.models.query import ModelQuery

    registry = ModelRegistry.load(_RESOURCES, custom_providers={})
    return {(provider, model.model_id): model for provider, model in registry.query(ModelQuery())}


@pytest.fixture
def bundled_runtime_models(
    monkeypatch: pytest.MonkeyPatch, _bundled_models: dict[tuple[str, str], Model]
) -> None:
    """Reuse only frozen Models at bootstrap. Each Runtime owns a fresh mutable registry."""
    from core.models.models import ModelRegistry
    from core.runtime import _bootstrap

    def load(
        resources_dir: Path,
        *,
        runtime_models_dir: Path,
        custom_providers: Mapping[str, Mapping[str, Any]],
    ) -> ModelRegistry:
        if resources_dir == _RESOURCES and custom_providers == {}:
            with contextlib.suppress(OSError):
                if not any(runtime_models_dir.iterdir()):
                    return ModelRegistry(_bundled_models)
        # Preserve normal loading for custom resources, populated or unreadable catalogs.
        return ModelRegistry.load(
            resources_dir, runtime_models_dir=runtime_models_dir, custom_providers=custom_providers
        )

    monkeypatch.setattr(_bootstrap, "ModelRegistry", SimpleNamespace(load=load))


@pytest.fixture(scope="session")
def _runtime_database_template(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, tuple[Path, ...]]:
    """Build empty canonical stores without running any startup services."""
    from core.database import open_database, write_bootstrap_marker
    from core.runtime.databases import canonical_database_specs

    template = tmp_path_factory.mktemp("runtime-databases")
    write_bootstrap_marker(template)
    specs = canonical_database_specs(template)
    for spec in specs:
        open_database(spec).close()
    paths = (Path("data-store.json"), *(spec.path.relative_to(template) for spec in specs))
    return template, paths


@pytest.fixture
def initialized_runtime_config(
    tmp_path: Path,
    _runtime_database_template: tuple[Path, tuple[Path, ...]],
    bundled_runtime_models: None,
) -> config.Config:
    """Start services with private copies of the empty stores and the bundled Models."""
    template, paths = _runtime_database_template
    data_dir = tmp_path / "data"
    for path in paths:
        target = data_dir / path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(template / path, target)
    return config.Config(data_dir=data_dir)

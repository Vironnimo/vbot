"""Shared Runtime fixtures: isolated current-format data directories and Runtimes."""

from __future__ import annotations

import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from core.runtime.runtime import Runtime
from core.utils.config import Config
from tests.session_store_support import prepare_session_store


@pytest.fixture(autouse=True)
def _clean_extension_modules() -> Iterator[None]:
    """Drop the synthetic ``vbot_ext`` namespace that user Extensions load into."""
    yield
    for module_name in list(sys.modules):
        if module_name == "vbot_ext" or module_name.startswith("vbot_ext."):
            del sys.modules[module_name]


@pytest.fixture
def config(tmp_path: Path, bundled_runtime_models: None) -> Config:
    data_dir = tmp_path / "data"
    prepare_session_store(data_dir)
    return Config(data_dir=data_dir)


@pytest.fixture
def runtime(initialized_runtime_config: Config) -> Iterator[Runtime]:
    """A started normal-mode Runtime over the isolated data directory."""
    runtime = Runtime(initialized_runtime_config)
    runtime.start()
    yield runtime
    runtime.stop()


@pytest.fixture(scope="module")
def shared_runtime(
    tmp_path_factory: pytest.TempPathFactory,
    isolated_module_loggers: None,
) -> Iterator[Runtime]:
    """One started Runtime per module for tests that only read its wiring.

    Tests using it must not change its data directory, settings, or registries;
    process environment changes through ``monkeypatch`` are fine because
    credential resolution reads the live process environment.
    """
    data_dir = tmp_path_factory.mktemp("shared-runtime") / "data"
    prepare_session_store(data_dir)
    runtime = Runtime(Config(data_dir=data_dir))
    runtime.start()
    try:
        yield runtime
    finally:
        runtime.stop()

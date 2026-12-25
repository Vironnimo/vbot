"""Ownership of persistent stores opened by the Channel test builders."""

import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest

from core.channels.state import ChannelStateStore
from tests.core.channels.engine_test_support import close_test_stores
from tests.session_store_support import prepare_session_store


@pytest.fixture(scope="session")
def _channel_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Register both empty stores once per worker, leaving no open connections."""
    template = tmp_path_factory.mktemp("channel-template")
    prepare_session_store(template)
    ChannelStateStore.open(template).close()
    return template


@pytest.fixture
def channel_data_directory(tmp_path: Path, _channel_template: Path) -> Path:
    """Keep each test's Sessions, Channel state and matching marker private."""
    for name in ("data-store.json", "sessions.db", "channels.db"):
        shutil.copy2(_channel_template / name, tmp_path)
    return tmp_path


@pytest.fixture(autouse=True)
def _close_helper_stores() -> Iterator[None]:
    try:
        yield
    finally:
        close_test_stores()

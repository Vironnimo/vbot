"""One empty, closed Session store template per test worker."""

from __future__ import annotations

import atexit
import shutil
import tempfile
from functools import cache
from pathlib import Path


@cache
def empty_session_store_template() -> Path:
    # Keep imports local so unrelated tests need not load the Session service.
    from core.database import write_bootstrap_marker
    from core.sessions import ChatSessionManager

    template = Path(tempfile.mkdtemp(prefix="vbot-empty-session-store-"))
    atexit.register(shutil.rmtree, template, ignore_errors=True)
    write_bootstrap_marker(template)
    ChatSessionManager(template).close()
    return template


def prepare_session_store(data_dir: Path) -> None:
    """Seed a new directory without replacing an existing marker or database."""
    marker = data_dir / "data-store.json"
    database = data_dir / "sessions.db"
    if marker.exists():
        return
    if database.exists():
        from core.database import write_bootstrap_marker

        write_bootstrap_marker(data_dir)
        return
    template = empty_session_store_template()
    data_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(template / marker.name, marker)
    shutil.copy2(template / database.name, database)

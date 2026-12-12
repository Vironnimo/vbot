"""Worktree marker values and read-only Git status projections."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

WORKTREE_FILE_NAME = ".vbot-worktree"


DATA_DIR_KEY = "data_dir"


DATA_OWNER_KEY = "data_owner"


DATA_OWNER_FILE_NAME = ".vbot-worktree-owner.json"


MANAGED_BRANCH_KEY = "managed_branch"


SERVER_PORT_KEY = "server_port"


UNKNOWN_VALUE = "unknown"


BRANCH_REF_PREFIX = "refs/heads/"


def _read_worktree_marker(marker_path: Path) -> dict[str, object] | None:
    """Read a worktree marker JSON object."""
    try:
        data = json.loads(marker_path.read_text(encoding="utf-8"))
    except OSError, UnicodeError, json.JSONDecodeError:
        return None

    if not isinstance(data, dict):
        return None

    return data


def _read_settings_port(data_dir: Path | None) -> int | None:
    """Read the configured server port from a data directory."""
    if data_dir is None:
        return None

    settings_path = data_dir / "settings.json"
    if not settings_path.exists():
        return None

    try:
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
    except OSError, UnicodeError, json.JSONDecodeError:
        return None

    if not isinstance(settings, dict):
        return None

    port = settings.get(SERVER_PORT_KEY)
    if isinstance(port, int) and not isinstance(port, bool) and 1 <= port <= 65_535:
        return port
    return None


def _worktree_server_port(
    marker_data: dict[str, object] | None, data_dir: Path | None
) -> int | None:
    """Return the worktree server's port: its settings, else the one recorded at creation.

    Tools that stop a worktree server must never fall back to vBot's default port,
    where another installation may be running.
    """
    port = _read_settings_port(data_dir)
    if port is not None:
        return port
    recorded = marker_data.get(SERVER_PORT_KEY) if marker_data is not None else None
    return (
        recorded
        if isinstance(recorded, int) and not isinstance(recorded, bool) and 1 <= recorded <= 65_535
        else None
    )


def _marker_data_dir(marker_data: dict[str, object] | None) -> tuple[str, Path | None]:
    """Return display and resolved data-dir values from marker data."""
    if marker_data is None:
        return UNKNOWN_VALUE, None

    raw_data_dir = marker_data.get(DATA_DIR_KEY)
    if not isinstance(raw_data_dir, str) or not raw_data_dir:
        return UNKNOWN_VALUE, None

    try:
        return raw_data_dir, Path(raw_data_dir).expanduser()
    except RuntimeError:
        return raw_data_dir, None


def _marker_managed_branch(marker_data: dict[str, object] | None) -> str:
    """Return a stable display value for marker managed-branch state."""
    if marker_data is None:
        return UNKNOWN_VALUE

    managed_branch = marker_data.get(MANAGED_BRANCH_KEY)
    if isinstance(managed_branch, bool):
        return str(managed_branch).lower()
    return UNKNOWN_VALUE


def _list_uncommitted_paths(worktree_path: Path) -> list[str] | None:
    """List uncommitted files even when status.showUntrackedFiles is disabled."""
    try:
        result = subprocess.run(
            ["git", "-C", str(worktree_path), "status", "--porcelain", "--untracked-files=normal"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None

    if result.returncode != 0:
        return None

    return [line for line in result.stdout.splitlines() if line.strip()]


def _read_worktree_branch_name(worktree_path: Path) -> str | None:
    """Read the currently checked-out branch in a worktree.

    Returns ``None`` when *worktree_path* has no ``.git`` entry: ``git -C``
    would otherwise climb to the enclosing repository and report its branch.
    """
    if not (worktree_path / ".git").exists():
        return None
    try:
        result = subprocess.run(
            ["git", "-C", str(worktree_path), "symbolic-ref", "-q", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None

    if result.returncode != 0:
        return None

    branch = result.stdout.strip()
    return branch.removeprefix(BRANCH_REF_PREFIX) if branch.startswith(BRANCH_REF_PREFIX) else None


def _read_worktree_registrations(repo_root: Path) -> dict[Path, str | None] | None:
    """Map Git's registered paths to their branches (None for detached checkouts).

    Compare the paths Git recorded without resolving links into another checkout.
    A failed listing is distinct from an absent registration.
    """
    try:
        result = subprocess.run(
            ["git", "worktree", "list", "--porcelain", "-z"],
            capture_output=True,
            text=True,
            cwd=repo_root,
            check=False,
        )
    except OSError:
        return None

    if result.returncode != 0:
        return None

    registrations: dict[Path, str | None] = {}
    current: Path | None = None
    for field in result.stdout.split("\0"):
        if field.startswith("worktree "):
            current = Path(field.removeprefix("worktree "))
            # An absent branch alone does not prove a detached HEAD (e.g. bare
            # repositories). Keep the path registered but its branch unknown.
            registrations[current] = ""
        elif current is not None and field == "detached":
            registrations[current] = None
        elif current is not None and field.startswith("branch " + BRANCH_REF_PREFIX):
            registrations[current] = field.removeprefix("branch " + BRANCH_REF_PREFIX)
    return registrations

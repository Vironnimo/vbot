"""The SSH authority captured for one RPC, queued input or Run.

Only this deny-only authority crosses bounded workers. Other context variables
can carry task-owned locks and must stay on their originating asyncio task.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.computers.ssh import SshDirectory

_ssh_allowed: ContextVar[bool | SshDirectory] = ContextVar("ssh_work_allowed", default=True)


def ssh_work_authority() -> bool | SshDirectory:
    return _ssh_allowed.get()


def ssh_work_allowed() -> bool:
    return _ssh_allowed.get() is not False


def captured_ssh_target() -> SshDirectory | None:
    current = ssh_work_authority()
    return None if isinstance(current, bool) else current


def intersect_ssh_authority(
    left: bool | SshDirectory, right: bool | SshDirectory
) -> bool | SshDirectory:
    if left is True:
        return right
    return left if right is True or left == right else False


@contextmanager
def admitted_ssh_scope(allowed: bool | SshDirectory) -> Iterator[None]:
    """Install the admitted Run's captured authority independently of its scheduler."""
    token = _ssh_allowed.set(allowed)
    try:
        yield
    finally:
        _ssh_allowed.reset(token)


@contextmanager
def ssh_work_scope(allowed: bool | SshDirectory) -> Iterator[None]:
    """Intersect nested operations with the current input or delegated directory."""
    with admitted_ssh_scope(intersect_ssh_authority(_ssh_allowed.get(), allowed)):
        yield


def restrict_ssh_work(allowed: bool | SshDirectory = False) -> None:
    """Narrow a running task after it accepts a less privileged steering input."""
    _ssh_allowed.set(intersect_ssh_authority(_ssh_allowed.get(), allowed))


def matches_working_directory(allowed: bool | SshDirectory, directory: SshDirectory | None) -> bool:
    if isinstance(allowed, bool):
        return allowed or directory is None
    return allowed == directory


def require_ssh_work(directory: SshDirectory | None) -> None:
    if not matches_working_directory(_ssh_allowed.get(), directory):
        if directory is None:
            raise PermissionError("This input is bound to an SSH directory and cannot run locally.")
        raise PermissionError("This input cannot use an SSH working directory.")


def scoped_ssh_work[T](allowed: bool | SshDirectory, call: Callable[[], T]) -> T:
    with ssh_work_scope(allowed):
        return call()

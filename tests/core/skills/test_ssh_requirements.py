"""One bounded SSH capability exchange per Project, with no local fallback."""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from core.computers import _ssh_process
from core.computers.ssh import SshDirectory
from core.skills._ssh_requirements import UNCHECKED, probe_requirements
from core.skills.requirements import RequirementCheck, SkillRequirements
from core.utils.ssh_authority import ssh_work_scope


def test_all_remote_requirements_share_one_connection_and_only_accept_complete_presence_frames(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = SshDirectory("work", "/repo")
    checks = [RequirementCheck("env", f"CAPABILITY_{i}") for i in range(134)]
    requirements = [SkillRequirements(required=check, optional=(check,)) for check in checks]
    replies: list[bytes] = []
    commands: list[bytes] = []
    opened = 0
    result = 0

    class Channel:
        process = SimpleNamespace(wait=lambda: result)

        def send(self, data: bytes) -> int:
            commands.append(data)
            return len(data)

        def recv(self, size: int) -> bytes:
            reply = replies.pop(0)
            assert len(reply) <= size
            return reply

        def read(self, size: int) -> bytes:
            return b""

        def close(self) -> None:
            pass

    @contextmanager
    def open_channel(*args: Any, timeout: float) -> Any:
        nonlocal opened
        opened += 1
        assert 0 < timeout <= 15
        yield Channel()

    monkeypatch.setattr(_ssh_process, "open_ssh", open_channel)
    first = b"vbot-skill-requirements:" + b"0" * 128
    replies.extend([first[:5], first[5:], b"vbot-skill-requirements:" + b"1" * 6])
    facts = probe_requirements(target, requirements)
    assert facts is not None
    assert facts.present == frozenset(checks[128:]) and facts.absent == frozenset(checks[:128])
    assert opened == 1 and len(commands) == 2
    with ssh_work_scope(False):
        assert probe_requirements(target, requirements) is None
    assert probe_requirements(target, []) == UNCHECKED
    assert opened == 1
    replies.extend([first, b"vbot-skill-requirements:00000x"])
    assert probe_requirements(target, requirements) is None
    replies.extend([first, b"vbot-skill-requirements:000000"])
    result = 255
    assert probe_requirements(target, requirements) is None

    def timeout(*args: Any, **kwargs: Any) -> Any:
        raise TimeoutError("offline")

    monkeypatch.setattr(_ssh_process, "open_ssh", timeout)
    assert probe_requirements(target, requirements) is None

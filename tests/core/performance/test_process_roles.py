"""Process attribution survives concurrent launches and PID reuse."""

from __future__ import annotations

import pytest

from core.performance import _process_roles, process_descendant_recorder, record_process
from core.performance._process_roles import discard_process_roles, process_roles


def test_reused_pid_cannot_inherit_or_erase_another_process_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    births = {7: 1.0, 8: 2.0, 10: 2.5}
    monkeypatch.setattr(_process_roles, "_ROOTS", {})
    monkeypatch.setattr(_process_roles, "_creation_time", births.get)
    record_process(7, "shell")
    record_process(8, "embedding")
    record_process(9, "shell")  # Already exited before registration.
    before = process_roles()
    assert before == {(7, 1.0): "shell", (8, 2.0): "embedding"}
    tag_child = process_descendant_recorder(7)
    assert tag_child is not None

    del births[8]
    births[7] = 3.0
    assert process_descendant_recorder(7) is None
    record_process(7, "mcp")  # Launched before the next sample prunes the old shell.
    tag_child(10)  # Notification delivered after its launcher exited.
    discard_process_roles(set(before))
    assert process_roles() == {(7, 3.0): "mcp", (10, 2.5): "shell"}

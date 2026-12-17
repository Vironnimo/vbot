from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests import cpu_pool


def test_a_run_waits_until_the_cores_it_asks_for_are_free(tmp_path: Path) -> None:
    first = cpu_pool.take(tmp_path, cores=5, size=2)
    assert len(first) == 2

    waiting = threading.Event()
    second: list[Any] = []
    thread = threading.Thread(
        target=lambda: second.extend(cpu_pool.take(tmp_path, 2, 2, waiting.set)), daemon=True
    )
    thread.start()
    assert waiting.wait(5)
    assert not second

    cpu_pool.release(first)
    thread.join(5)
    assert len(second) == 2
    cpu_pool.release(second)


class _PluginManager:
    def __init__(self) -> None:
        self.plugins: dict[str, Any] = {}

    def register(self, plugin: Any, name: str) -> str:
        self.plugins[name] = plugin
        return name

    def get_plugin(self, name: str) -> Any:
        return SimpleNamespace(stats={"passed": [1, 2, 3]}) if name == "terminalreporter" else None


def _config(workers: int) -> Any:
    option = SimpleNamespace(numprocesses=workers, tx=["popen"] * workers)
    return SimpleNamespace(
        option=option,
        getoption=lambda name, default=None: getattr(option, name, default),
        pluginmanager=_PluginManager(),
        rootpath=Path("checkout"),
    )


@pytest.mark.parametrize(
    ("environment", "claims"),
    [({}, True), ({"CI": "true"}, False), ({cpu_pool.HELD_VARIABLE: "1"}, False)],
    ids=["local", "ci", "inside a run holding cores"],
)
def test_a_run_starts_no_more_workers_than_the_pool_grants_and_logs_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, environment: dict[str, str], claims: bool
) -> None:
    # This test itself runs inside a pytest run that holds cores; claim() marks the
    # environment, which the monkeypatch restores.
    monkeypatch.delenv(cpu_pool.HELD_VARIABLE, raising=False)
    monkeypatch.setenv("CI", "")
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(cpu_pool, "pool_size", lambda: 4)
    config = _config(workers=12)

    cpu_pool.claim(config, tmp_path)

    if not claims:
        assert config.option.numprocesses == 12
        assert not config.pluginmanager.plugins
        return
    assert config.option.numprocesses == 4
    assert config.option.tx == ["popen"] * 4
    assert not cpu_pool.active()
    [run] = config.pluginmanager.plugins.values()
    run.pytest_sessionfinish(exitstatus=0)
    monkeypatch.setattr(cpu_pool, "RUN_LOG_LIMIT", 4)
    (tmp_path / cpu_pool.RUN_LOG).write_text('{"previous":true}\n', encoding="utf-8")
    run.pytest_unconfigure(config)

    assert cpu_pool.HELD_VARIABLE not in os.environ
    previous = tmp_path / f"{cpu_pool.RUN_LOG}.1"
    assert json.loads(previous.read_text(encoding="utf-8")) == {"previous": True}
    [line] = (tmp_path / cpu_pool.RUN_LOG).read_text(encoding="utf-8").splitlines()
    record = json.loads(line)
    assert (record["cores_asked"], record["cores"]) == (12, 4)
    assert (record["exit"], record["passed"]) == (0, 3)
    # A later run in this interpreter must claim its cores again, even if its
    # plugin is blocked and pytest would never invoke its unconfigure hook.
    retry = _config(workers=4)
    monkeypatch.setattr(retry.pluginmanager, "register", lambda *_: None)
    with pytest.raises(pytest.UsageError):
        cpu_pool.claim(retry, tmp_path)
    assert cpu_pool.active()
    cpu_pool.release(cpu_pool.take(tmp_path, 4, 4, lambda: pytest.fail("Leaked a core")))

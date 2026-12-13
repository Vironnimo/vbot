"""Smoke test of the live background-completion Provider probe CLI."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import re
import sys
from pathlib import Path
from types import ModuleType
from typing import override

import pytest

from tests.core.chat.chat_loop_support import StubAdapter, StubAgent, StubModels, StubRuntime

PROJECT_ROOT = Path(__file__).resolve().parents[2]
MODULE_PATH = PROJECT_ROOT / "scripts" / "probe_background_completion.py"


def _load_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("background_completion_probe", MODULE_PATH)
    if spec is None or spec.loader is None:
        raise AssertionError(f"Unable to load module from {MODULE_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


PROBE = _load_module()


def test_probe_delivers_completions_and_skips_unavailable_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = PROBE.TARGETS["opencode-go"]

    class EchoAdapter(StubAdapter):
        @override
        async def stream(self, messages, **kwargs):
            token = re.search(r"VBOT_COMPLETION_[0-9A-F]+", json.dumps(messages))
            assert token is not None
            yield {"type": "content_delta", "text": token.group()}
            yield {"type": "finish", "reason": "stop"}

    class Runtime(StubRuntime):
        def __init__(self, _config: object, *, safe_startup_mode: str) -> None:
            assert safe_startup_mode == "verification"
            super().__init__(
                data_dir=tmp_path,
                agent=StubAgent(id="coder", model=target.agent_model),
                adapter=EchoAdapter([]),
                models=StubModels({(target.provider, target.model): 100_000}),
            )

        def start(self) -> None:
            pass

        async def aclose(self) -> None:
            await self.chat_runs.aclose()
            self.chat_sessions.close()

    monkeypatch.setattr(PROBE, "Runtime", Runtime)
    monkeypatch.setattr(PROBE, "Config", lambda **_: None)

    code = asyncio.run(PROBE._run(PROBE._parser().parse_args([])))

    report = json.loads(capsys.readouterr().out)
    assert (code, report["passed"]) == (1, False)
    assert report["cases"] == len(PROBE.TARGETS)
    cases = {result["provider"]: result for result in report["results"]}
    assert cases[target.provider]["passed"] is True
    assert cases["openai"]["status"] == "unavailable"

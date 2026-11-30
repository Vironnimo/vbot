"""Runtime work must leave asyncio's default executor available for networking."""

from __future__ import annotations

import ast
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
_PACKAGES = ("cli", "core", "desktop", "server", "resources/extensions", "vbot_extension_sdk")


def _violations(source: str) -> list[int]:
    if "to_thread" not in source and "run_in_executor" not in source:
        return []
    nodes = tuple(ast.walk(ast.parse(source)))
    modules = {"asyncio", "asyncio.threads"}
    lines: set[int] = set()
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in {"asyncio", "asyncio.threads"} and alias.asname:
                    modules.add(alias.asname)
                    if alias.name == "asyncio":
                        modules.add(f"{alias.asname}.threads")
        elif isinstance(node, ast.ImportFrom) and node.module in {"asyncio", "asyncio.threads"}:
            for alias in node.names:
                if alias.name == "to_thread":
                    lines.add(node.lineno)
                elif node.module == "asyncio" and alias.name == "threads":
                    modules.add(alias.asname or alias.name)

    calls = {node.func: node for node in nodes if isinstance(node, ast.Call)}
    for node in nodes:
        if not isinstance(node, ast.Attribute):
            continue
        if node.attr == "to_thread" and ast.unparse(node.value) in modules:
            # A callback default, partial or alias uses the same executor when called.
            lines.add(node.lineno)
        elif node.attr == "run_in_executor":
            # Keeping the executor explicit at submission also covers a bound method
            # passed as a callback without its executor.
            call = calls.get(node)
            if call is None:
                lines.add(node.lineno)
                continue
            executor = (
                call.args[0]
                if call.args
                else next((kw.value for kw in call.keywords if kw.arg == "executor"), None)
            )
            if executor is None or isinstance(executor, ast.Constant) and executor.value is None:
                lines.add(node.lineno)
    return sorted(lines)


def test_application_keeps_asyncio_default_executor_available() -> None:
    findings = [
        f"{path.relative_to(_ROOT).as_posix()}:{line}"
        for package in _PACKAGES
        for path in sorted((_ROOT / package).rglob("*.py"))
        for line in _violations(path.read_text(encoding="utf-8"))
    ]
    assert not findings, "Use the blocking operation owner's worker:\n" + "\n".join(findings)

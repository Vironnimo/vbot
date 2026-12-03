"""Python imports and script paths in the permitted working directory."""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from core.tools import _shell_hint_common as shell_hint_common
from core.tools import shell_hints
from tests.core.permissions.command_check_support import restricted
from tests.core.tools.shell_hint_test_support import (
    annotate_failure,
)


def _project(tmp_path: Path) -> Path:
    """A working directory holding the package `shop`, a `tests` folder and tools/source_id.py."""
    (tmp_path / "shop").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "source_id.py").touch()
    return tmp_path


def _import_traceback(script: Path, module: str) -> str:
    return (
        "Traceback (most recent call last):\n"
        f'  File "{script}", line 13, in <module>\n'
        f"    from {module}.cart import Cart\n"
        f"ModuleNotFoundError: No module named '{module}'\n"
    )


_RUN_AS_MODULE = (
    "Python cannot import '{module}' because running `tests/test_cart.py` by path puts its "
    "directory `tests` on the import path instead of the working directory, where "
    "'{module}' is. Run it as a module from the working directory instead: "
    "`python -m tests.test_cart`."
)


def _suggested_call(hint: str | None) -> str:
    """The call a hint suggests: its last code span."""
    assert hint is not None
    spans: list[str] = re.findall(r"`([^`]+)`", hint)
    return spans[-1]


_PYTHONPATH = {True: "$env:PYTHONPATH = (Get-Location).Path; ", False: "PYTHONPATH=. "}


@pytest.mark.parametrize("powershell", [False, True])
@pytest.mark.parametrize(
    ("command", "module", "call"),
    [
        ("python tests/test_cart.py", "shop", "python -m tests.test_cart"),
        (
            "python tests\\test_cart.py 2>&1 | Select-Object -Last 5",
            "tests",
            "python -m tests.test_cart",
        ),
        (
            '& "C:/venv/Scripts/python.exe" -u tests/test_cart.py',
            "shop",
            '& "C:/venv/Scripts/python.exe" -u -m tests.test_cart',
        ),
        ("python {script}", "shop", "python -m tests.test_cart"),
        # Every argument after the script stays, up to a redirection or the statement's end.
        (
            "python tests/test_cart.py --impl shop.fast.total 20000 'two words' > out.txt; echo",
            "shop",
            "python -m tests.test_cart --impl shop.fast.total 20000 'two words'",
        ),
        # -m cannot run a script from a directory that is no module name.
        (
            "python .scratch/probe.py --offline",
            "shop",
            "{pythonpath}python .scratch/probe.py --offline",
        ),
        (
            "python -X utf8 .scratch/probe.py 2>&1",
            "shop",
            "{pythonpath}python -X utf8 .scratch/probe.py",
        ),
    ],
)
def test_module_not_found_from_script_run_by_path_names_module_run(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    powershell: bool,
    command: str,
    module: str,
    call: str,
) -> None:
    monkeypatch.setattr(shell_hint_common, "_POWERSHELL", powershell)
    workdir = _project(tmp_path)
    scratch = ".scratch" in command
    script = workdir / (".scratch/probe.py" if scratch else "tests/test_cart.py")

    hint = annotate_failure(
        command.format(script=f'"{script}"'), 1, _import_traceback(script, module), workdir=workdir
    )

    assert hint is not None
    if not scratch:
        assert hint.startswith(_RUN_AS_MODULE.format(module=module).split(" Run it as")[0])
    assert _suggested_call(hint) == call.format(pythonpath=_PYTHONPATH[powershell])


def test_module_not_found_picks_the_script_the_traceback_names(tmp_path: Path) -> None:
    workdir = _project(tmp_path)
    command = (
        "python tests/test_orders.py 2>&1 | Select-Object -Last 20; "
        "python tests/test_cart.py 2>&1 | Select-Object -Last 3; "
        "python tests/test_stock.py 2>&1 | Select-Object -Last 3"
    )
    # The first script passed; the tails of the other two tracebacks survived.
    output = "OK: 64 checks passed\n\n" + "\n".join(
        _import_traceback(workdir / "tests" / name, "shop").removeprefix(
            "Traceback (most recent call last):\n"
        )
        for name in ("test_cart.py", "test_stock.py")
    )

    hint = annotate_failure(command, 1, output, workdir=workdir)

    assert hint == _RUN_AS_MODULE.format(module="shop")


@pytest.mark.parametrize(
    ("command", "output", "workdir_known", "expected"),
    [
        (
            "pytest tests/test_cart.py",
            "E   ModuleNotFoundError: No module named 'shop'",
            True,
            "'shop' is in the working directory, but the working directory is not on Python's "
            "import path for this command. Run Python from the working directory with -m, "
            "such as `python -m pytest`, or add the working directory to PYTHONPATH.",
        ),
        *(
            (
                "python -m flask run",
                "Traceback (most recent call last):\nModuleNotFoundError: No module named 'flask'",
                known,
                "Python cannot import 'flask': this interpreter finds no package or module of "
                "that name. Check the spelling; if the project has a virtual environment, run "
                "its interpreter, otherwise install the package.",
            )
            for known in (True, False)
        ),
        *(
            (
                'python -c "import shop.api"',
                output,
                True,
                "Python imported the package 'shop', but it has no module 'api', and the "
                "working directory has no shop/api.py.",
            )
            for output in (
                "ModuleNotFoundError: No module named 'shop.api'\n",
                # A program that reports the failed import itself.
                "the engine is not usable yet (ModuleNotFoundError: No module named 'shop.api')\n",
            )
        ),
        (
            "python app.py",
            "ModuleNotFoundError: No module named 'shop.api'; 'shop' is not a package",
            False,
            "Python cannot import 'shop.api': 'shop' is a single module, not a package, so it "
            "has no submodules. Import 'api' from the module that defines it.",
        ),
        # Python run with -m, or code from -c or stdin, has the directory it starts in
        # on its import path: the import failed in a process that ran elsewhere, such
        # as one the command started, and -m is no fix.
        (
            "python -m unittest tests.test_crash",
            "AssertionError: the writer failed; stderr=Traceback (most recent call last):\n"
            '  File "<string>", line 3, in <module>\n'
            "ModuleNotFoundError: No module named 'shop'\n",
            True,
            "runs with another working directory or import path",
        ),
        (
            "cd tests; @'\nimport shop\n'@ | python -",
            "Traceback (most recent call last):\n"
            '  File "<stdin>", line 1, in <module>\n'
            "ModuleNotFoundError: No module named 'shop'\n",
            True,
            "runs with another working directory or import path",
        ),
        # Only a subdirectory has the module; Python does not search there.
        (
            "@'\nfrom source_id import source_id\n'@ | python -",
            "Traceback (most recent call last):\n"
            '  File "<stdin>", line 1, in <module>\n'
            "ModuleNotFoundError: No module named 'source_id'\n",
            True,
            "tools/source_id.py",
        ),
    ],
)
def test_import_failures_name_where_python_looked(
    tmp_path: Path, command: str, output: str, workdir_known: bool, expected: str
) -> None:
    workdir = _project(tmp_path) if workdir_known else None

    hint = annotate_failure(command, 1, output, workdir=workdir)

    assert hint is not None and expected in hint


@pytest.mark.parametrize(
    ("files", "names", "omits"),
    [
        # tests/ without __init__.py loses to a regular `tests` package elsewhere.
        (("tests/test_errors.py",), ("tests/test_errors.py", "tests/__init__.py"), ()),
        (
            ("tests/__init__.py", "tests/test_errors.py"),
            ("tests/test_errors.py", "sys.path", "__file__", "__path__"),
            ("__init__.py", "-m"),
        ),
        # A module that is not there: the hint informs and never asks to write it.
        (("tests/support.py",), ("tests/test_errors.py",), ("create", "Add", "write")),
    ],
)
def test_a_missing_submodule_names_what_the_working_directory_holds(
    tmp_path: Path, files: tuple[str, ...], names: tuple[str, ...], omits: tuple[str, ...]
) -> None:
    for name in files:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).touch()
    output = (
        "Traceback (most recent call last):\n"
        '  File "C:\\Python314\\Lib\\unittest\\loader.py", line 137, in loadTestsFromName\n'
        "ModuleNotFoundError: No module named 'tests.test_errors'\n\n"
        "FAILED (errors=1)"
    )

    hint = annotate_failure("python -m unittest tests.test_errors", 1, output, workdir=tmp_path)

    assert hint is not None
    for text in names:
        assert text in hint
    for text in omits:
        assert text not in hint


@pytest.mark.parametrize(
    ("command", "missing", "call"),
    [
        # A module name written as the script's path.
        (
            "python tools.quote_check.py snippets --find 'a b'; python tools.quote_check.py x",
            "tools.quote_check.py",
            "python tools/quote_check.py snippets --find 'a b'",
        ),
        # The same name in a subdirectory, and a similar name beside it.
        (
            "python -u quote_check.py --limit 1",
            "quote_check.py",
            "python -u tools/quote_check.py --limit 1",
        ),
        ("python tools/qoute_check.py", "tools/qoute_check.py", "python tools/quote_check.py"),
        # An interpreter in a variable: the path without a made-up call.
        ("& $python tools/qoute_check.py", "tools/qoute_check.py", ""),
        ("python report.py", "report.py", None),
    ],
)
def test_a_script_python_cannot_open_names_the_existing_path(
    tmp_path: Path, command: str, missing: str, call: str | None
) -> None:
    """*call* is the suggested call, "" for a hint without one, None for no hint."""
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "quote_check.py").touch()
    # Python names the absolute path in its repr form.
    output = (
        f"C:\\Python314\\python.exe: can't open file {str(tmp_path / missing)!r}: "
        "[Errno 2] No such file or directory"
    )

    hint = annotate_failure(command, 2, output, workdir=tmp_path)

    if call is None:
        assert hint is None
    else:
        assert hint is not None and "tools/quote_check.py" in hint
        assert re.findall(r"`([^`]+)`", hint)[-1:] == ([call] if call else [])
    # A hint names no path the Session's permission rules refuse.
    denied = restricted(tmp_path, deny=["Read(tools/**)"])
    assert annotate_failure(command, 2, output, workdir=tmp_path, permissions=denied) is None


@pytest.mark.parametrize(
    ("rules", "command", "output", "forbidden"),
    [
        (
            ["Read(src/privatepackage/__init__.py)"],
            'python -c "import privatepackage"',
            "ModuleNotFoundError: No module named 'privatepackage'",
            "src/privatepackage/",
        ),
        (
            ["Read(secret.py)"],
            'python -c "import secret"',
            "ModuleNotFoundError: No module named 'secret'",
            "working directory",
        ),
        (
            ["Read(src)"],
            'python -c "import privatepackage"',
            "ModuleNotFoundError: No module named 'privatepackage'",
            "src/privatepackage/",
        ),
        (
            ["Read(tests/__init__.py)"],
            "python -m unittest tests.test_errors",
            "ModuleNotFoundError: No module named 'tests.test_errors'",
            "__init__.py",
        ),
        (
            ["Read(tests/missing.py)"],
            "python -m unittest tests.missing",
            "ModuleNotFoundError: No module named 'tests.missing'",
            "working directory has no",
        ),
        (
            ["Read(tools/quote_check.py)"],
            "python tools.quote_check.py",
            "python: can't open file '{root}/tools.quote_check.py': [Errno 2] missing",
            "tools/quote_check.py",
        ),
        (
            ["Read(tools/quote_check.py)"],
            "python tools/qoute_check.py",
            "python: can't open file '{root}/tools/qoute_check.py': [Errno 2] missing",
            "tools/quote_check.py",
        ),
    ],
)
def test_python_failure_hints_do_not_inspect_denied_entries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rules: list[str],
    command: str,
    output: str,
    forbidden: str,
) -> None:
    for name in (
        "src/privatepackage/__init__.py",
        "secret.py",
        "tests/test_errors.py",
        "tests/__init__.py",
        "tools/quote_check.py",
    ):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    permissions = restricted(tmp_path, deny=rules)
    touched: list[Path] = []

    # The boundary resolves links itself. Detect the actual hint's stat/list calls,
    # including checks that happen before a later refusal hides their result.
    for method in ("is_file", "is_dir", "iterdir"):
        original = getattr(Path, method)

        def guarded(
            path: Path, *args: Any, _original: Callable[..., Any] = original, **kwargs: Any
        ) -> Any:
            if permissions.check_path(path, "read") is not None:
                touched.append(path)
            return _original(path, *args, **kwargs)

        monkeypatch.setattr(Path, method, guarded)

    hint = shell_hints.annotate_failure(
        command,
        1,
        output.format(root=tmp_path.as_posix()),
        workdir=tmp_path,
        permissions=permissions,
    )

    assert not touched
    assert hint is None or forbidden not in hint


def test_python_import_hint_keeps_readable_package_under_permission_rules(tmp_path: Path) -> None:
    marker = tmp_path / "src" / "privatepackage" / "__init__.py"
    marker.parent.mkdir(parents=True)
    marker.touch()
    permissions = restricted(tmp_path, deny=["Read(unrelated)"])

    hint = shell_hints.annotate_failure(
        'python -c "import privatepackage"',
        1,
        "ModuleNotFoundError: No module named 'privatepackage'",
        workdir=tmp_path,
        permissions=permissions,
    )

    assert hint is not None and "src/privatepackage/" in hint

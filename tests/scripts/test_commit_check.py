from __future__ import annotations

import json
import subprocess
import sys
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from scripts import commit_check
from scripts.package_build import PYTHON_VERSION

UNFORMATTED = "value  =  {'a':1}\n"
FORMATTED = 'value = {"a": 1}\n'


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=root, capture_output=True, text=True, check=True
    ).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "test@example.invalid")
    _git(tmp_path, "config", "user.name", "Test")
    _git(tmp_path, "config", "core.autocrlf", "false")
    return tmp_path


def _staged_content(root: Path, path: str) -> str:
    return _git(root, "show", f":{path}")


def test_fixes_are_restaged_only_for_fully_staged_files(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Another session's unstaged edit of a committed file must stay as it is.
    # mypy, not under test here, starts without a cache: tens of seconds under load.
    monkeypatch.setattr(commit_check, "check_types", lambda *_arguments: [])
    _write(repo, "other.py", FORMATTED)
    _git(repo, "add", "other.py")
    _git(repo, "commit", "-q", "-m", "other", "--no-verify")
    _write(repo, "other.py", UNFORMATTED)
    _write(repo, "staged.py", UNFORMATTED)
    _git(repo, "add", "staged.py")

    assert commit_check.main(repo) == 0

    assert (repo / "staged.py").read_text() == FORMATTED
    assert _staged_content(repo, "staged.py") == FORMATTED
    assert (repo / "other.py").read_text() == UNFORMATTED
    assert _git(repo, "diff", "--cached", "--name-only").split() == ["staged.py"]
    assert "FIXED and re-staged" in capsys.readouterr().out

    # Checking the fixed commit again finds nothing to fix.
    assert commit_check.main(repo) == 0
    assert "FIXED" not in capsys.readouterr().out


def test_partially_staged_file_is_left_alone_and_blocks(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(commit_check, "check_types", lambda *_arguments: [])
    (repo / "module.py").write_text(UNFORMATTED)
    _git(repo, "add", "module.py")
    work_in_progress = UNFORMATTED + "other  =  2\n"
    (repo / "module.py").write_text(work_in_progress)

    assert commit_check.main(repo) == 1

    assert (repo / "module.py").read_text() == work_in_progress
    assert _staged_content(repo, "module.py") == UNFORMATTED


def test_mypy_errors_block_unless_in_unstaged_work_in_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = "\n".join(
        [
            # A note without an error, as mypy prints for committed files, never blocks.
            "tests/committed.py:7: note: By default the bodies of untyped functions are not"
            " checked, consider using --check-untyped-defs  [annotation-unchecked]",
            "core\\staged.py:3: error: Incompatible return value  [return-value]",
            "core/caller.py:9: error: Missing positional argument  [call-arg]",
            "core/wip.py:1:5: error: Name 'x' is not defined  [name-defined]",
            "core/wip.py:1: note: See https://mypy.readthedocs.io",
            "tests/other.py:7: note: By default the bodies of untyped functions are not"
            " checked, consider using --check-untyped-defs  [annotation-unchecked]",
            "C:\\checkout\\core\\absolute.py:2: error: Missing type  [no-untyped-def]",
            "core/wip:other.py:1: error: Missing type  [no-untyped-def]",
            "Found 3 errors in 3 files (checked 4 source files)",
        ]
    )

    blocking, in_progress = commit_check.split_mypy_output(
        output, staged={"core/staged.py"}, dirty={"core/wip.py", "core/wip:other.py"}
    )

    assert blocking == [
        "core\\staged.py:3: error: Incompatible return value  [return-value]",
        "core/caller.py:9: error: Missing positional argument  [call-arg]",
        "C:\\checkout\\core\\absolute.py:2: error: Missing type  [no-untyped-def]",
    ]
    assert in_progress == [
        "core/wip.py:1:5: error: Name 'x' is not defined  [name-defined]",
        "core/wip.py:1: note: See https://mypy.readthedocs.io",
        "core/wip:other.py:1: error: Missing type  [no-untyped-def]",
    ]

    # A missing type checker exits 1 just like a type error, without a source location.
    failure = "python: No module named mypy"
    monkeypatch.setattr(
        commit_check,
        "_run",
        lambda command, cwd: subprocess.CompletedProcess(command, 1, "", failure),
    )
    results = commit_check.check_types(tmp_path, ["core"], set(), set())
    assert results and all(step.blocking and step.details == failure for step in results)


@pytest.mark.parametrize(
    ("path", "checked"),
    [
        ("core/model_tasks/speech_worker.py", True),
        # It holds the mypy version and configuration.
        ("pyproject.toml", True),
        # The embedding environment runs on vBot's Python.
        ("core/model_tasks/embedding_worker.py", False),
        ("core/model_tasks/speech_local.py", False),
    ],
)
def test_older_python_files_are_type_checked_against_that_python_when_they_can_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str, checked: bool
) -> None:
    # Managed speech environments also run the worker on an older Python than vBot's;
    # its package's other modules run on vBot's Python and are not checked.
    monkeypatch.setattr(commit_check, "check_types", lambda *_arguments: [])
    commands: list[list[str]] = []
    error = "core/model_tasks/speech_worker.py:9: error: Module has no attribute  [attr-defined]"

    def run(command: list[str], cwd: Path) -> Any:
        commands.append(command)
        failed = "--python-version" in command
        return subprocess.CompletedProcess(command, int(failed), error if failed else "", "")

    monkeypatch.setattr(commit_check, "_run", run)
    (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
    _write(tmp_path, path, FORMATTED if path.endswith(".py") else "")

    results = commit_check.check_python(tmp_path, [path], set())

    version = commit_check.OLDER_PYTHON_VERSION
    older = [command for command in commands if "--python-version" in command]
    if checked:
        assert older == [
            [sys.executable, "-m", "mypy", "--python-version", version, "--follow-imports", "skip"]
            + list(commit_check.OLDER_PYTHON_FILES)
        ]
        assert (f"mypy {version}", "FAIL", True, error) in results
    else:
        assert older == []


def test_older_python_checks_target_the_oldest_python_running_the_speech_worker() -> None:
    """Every speech environment runs the worker: Ruff, the hook and CI check the oldest one.

    Once every environment runs on vBot's Python, drop these checks instead.
    """
    root = Path(__file__).resolve().parents[2]
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    recipes = project["tool"]["vbot"]["local-tts"].values()
    # Managed STT has no recipe and, like a recipe without `python`, runs on vBot's.
    versions = {PYTHON_VERSION, *(recipe.get("python", PYTHON_VERSION) for recipe in recipes)}
    oldest = min(versions, key=lambda version: tuple(map(int, version.split("."))))
    assert oldest != PYTHON_VERSION, "every speech environment runs on vBot's Python"
    assert oldest == commit_check.OLDER_PYTHON_VERSION
    targets = project["tool"]["ruff"]["per-file-target-version"]
    assert commit_check.OLDER_PYTHON_FILES == ("core/model_tasks/speech_worker.py",)
    assert targets["core/model_tasks/speech_worker.py"] == "py" + oldest.replace(".", "")
    workflow = (root / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert f"--python-version {oldest} --follow-imports skip" in workflow


@pytest.mark.parametrize(
    ("path", "source", "all_styles"),
    [
        ("webui/src/lib/i18n.js", True, False),
        ("webui/scripts/build-extension-pages.mjs", True, False),
        ("resources/extensions/swarm/ui/SwarmPage.svelte", True, False),
        ("tests/fixtures/extension-pages/alpha/ui/main.js", True, False),
        ("webui/package.json", False, True),
        ("webui/package-lock.json", False, True),
        ("webui/eslint.config.js", False, True),
        ("webui/prettier.config.js", False, True),
        ("webui/vite.config.js", False, False),
        ("resources/extensions/swarm/web/index.js", False, False),
        ("scripts/perf_load_suite/ui-probe/ui-probe.mjs", False, False),
    ],
)
def test_webui_changes_select_the_checks_they_can_affect(
    path: str, source: bool, all_styles: bool
) -> None:
    scope = commit_check.webui_scope([path])

    assert (scope.sources == [path], scope.all_styles) == (source, all_styles)


LOCKED_PACKAGES: dict[str, dict[str, object]] = {
    "node_modules/vite": {
        "version": "8.0.3",
        "resolved": "https://registry.npmjs.org/vite/-/vite-8.0.3.tgz",
        "integrity": "sha512-vite",
        "dev": True,
    },
    # npm installs an optional package only on the platforms it names.
    "node_modules/fsevents": {
        "version": "2.3.3",
        "resolved": "https://registry.npmjs.org/fsevents/-/fsevents-2.3.3.tgz",
        "integrity": "sha512-fsevents",
        "optional": True,
        "os": ["darwin"],
    },
}
INSTALLED_PACKAGES = {"node_modules/vite": LOCKED_PACKAGES["node_modules/vite"]}
# npm copies the manifest's dependency maps into the lock's root entry.
DEPENDENCIES = {"devDependencies": {"vite": "^8.0.0"}, "optionalDependencies": {"fsevents": "^2"}}


def _webui_project(
    root: Path, monkeypatch: pytest.MonkeyPatch, installed: Mapping[str, object] | None
) -> list[str]:
    """Give *root* a WebUI with *installed* packages; return the commands the checks start.

    ``installed`` None means node_modules lacks npm's installation record.
    Each command is recorded and succeeds without starting a process.
    """
    webui = root / "webui"
    for package in ("prettier", "eslint"):
        manifest = webui / "node_modules" / package / "package.json"
        (manifest.parent / "bin").mkdir(parents=True)
        (manifest.parent / "bin" / f"{package}.js").touch()
        manifest.write_text(json.dumps({"bin": {package: f"bin/{package}.js"}}), encoding="utf-8")
    root_entry = {"name": "vbot-webui", **DEPENDENCIES}
    lock = {"lockfileVersion": 3, "packages": {"": root_entry, **LOCKED_PACKAGES}}
    (webui / "package-lock.json").write_text(json.dumps(lock), encoding="utf-8")
    (webui / "package.json").write_text(json.dumps(root_entry), encoding="utf-8")
    if installed is not None:
        record = {"lockfileVersion": 3, "packages": installed}
        (webui / "node_modules" / ".package-lock.json").write_text(
            json.dumps(record), encoding="utf-8"
        )
    (webui / "src" / "lib").mkdir(parents=True)
    _write(root, "webui/src/lib/i18n.js", "export const locale = 'en';\n")
    commands: list[str] = []

    def run(command: list[str], cwd: Path) -> Any:
        # "node <root>/webui/node_modules/eslint/bin/eslint.js ..." -> "node eslint ..."
        shown = [
            Path(part).stem if Path(part).suffix in {".js", ".cmd"} else part for part in command
        ]
        commands.append(" ".join(shown))
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(commit_check, "_run", run)
    monkeypatch.setattr(commit_check.shutil, "which", lambda name: name)
    return commands


@pytest.mark.parametrize(
    ("installed", "runs"),
    [
        (INSTALLED_PACKAGES, True),
        (
            {"node_modules/vite": {**INSTALLED_PACKAGES["node_modules/vite"], "version": "8.0.1"}},
            False,
        ),
        (
            {"node_modules/vite": {**INSTALLED_PACKAGES["node_modules/vite"], "dev": False}},
            False,
        ),
        ({}, False),
        ({**INSTALLED_PACKAGES, "node_modules/left-pad": {"version": "1.3.0"}}, False),
        (None, False),
    ],
    ids=[
        "as locked",
        "other version",
        "other entry",
        "missing package",
        "extra package",
        "missing installation record",
    ],
)
def test_webui_checks_refuse_packages_that_differ_from_the_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    installed: Mapping[str, object] | None,
    runs: bool,
) -> None:
    commands = _webui_project(tmp_path, monkeypatch, installed)

    results = commit_check.check_frontend(tmp_path, ["webui/src/lib/i18n.js"], set())

    if runs:
        assert not any(result.blocking for result in results)
        assert any(command.startswith("node prettier") for command in commands)
    else:
        # The WebUI checks refuse until `npm ci` installs the locked packages.
        assert [(result.label, result.blocking) for result in results] == [("webui deps", True)]
        assert commands == []


@pytest.mark.parametrize(
    ("installed", "missing", "reported_package"),
    [
        ({}, "prettier/package.json", "vite"),
        (INSTALLED_PACKAGES, "eslint/package.json", "eslint"),
        (INSTALLED_PACKAGES, "prettier/bin/prettier.js", "prettier"),
    ],
)
def test_webui_checks_refuse_incomplete_installations_before_running_any_tool(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    installed: Mapping[str, object],
    missing: str,
    reported_package: str,
) -> None:
    commands = _webui_project(tmp_path, monkeypatch, installed)
    (tmp_path / "webui" / "node_modules" / missing).unlink()

    (result,) = commit_check.check_frontend(tmp_path, ["webui/src/lib/i18n.js"], set())

    assert result.blocking and result.label == "webui deps"
    assert reported_package in result.details
    assert commands == []


@pytest.mark.parametrize("missing", ["node_modules", "node", "npm"])
def test_webui_checks_skip_without_an_installation_or_required_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    commands = _webui_project(
        tmp_path, monkeypatch, {} if missing == "node" else INSTALLED_PACKAGES
    )
    if missing == "node_modules":
        (tmp_path / "webui" / "node_modules").rename(tmp_path / "unused")
    else:
        monkeypatch.setattr(
            commit_check.shutil, "which", lambda name: None if Path(name).stem == missing else name
        )

    (result,) = commit_check.check_frontend(tmp_path, ["webui/eslint.config.js"], set())

    assert not result.blocking and result.status.startswith("SKIPPED")
    assert commands == []


@pytest.mark.parametrize("path", ["webui/eslint.config.js", "webui/package-lock.json"])
def test_webui_tool_changes_check_every_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    commands = _webui_project(tmp_path, monkeypatch, INSTALLED_PACKAGES)

    results = commit_check.check_frontend(tmp_path, [path], set())

    assert commands == ["npm run format:check", "npm run lint"]
    assert not any(result.blocking for result in results)


@pytest.mark.parametrize(
    ("manifest", "runs"),
    [
        (DEPENDENCIES, True),
        # npm leaves out of the lock a dependency that optionalDependencies lists too.
        ({**DEPENDENCIES, "dependencies": {"fsevents": "^2"}}, True),
        ({**DEPENDENCIES, "devDependencies": {"vite": "^8.1.0"}}, False),
    ],
    ids=["as locked", "optional listed twice", "edited without npm install"],
)
def test_webui_checks_refuse_a_package_manifest_the_lock_does_not_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, manifest: Mapping[str, object], runs: bool
) -> None:
    commands = _webui_project(tmp_path, monkeypatch, INSTALLED_PACKAGES)
    _write(tmp_path, "webui/package.json", json.dumps({"name": "vbot-webui", **manifest}))

    results = commit_check.check_frontend(tmp_path, ["webui/package.json"], set())

    if runs:
        assert not any(result.blocking for result in results)
        assert "npm run lint" in commands
    else:
        # `npm ci`, as CI runs it, would refuse the lock; `npm install` updates it.
        assert [(result.label, result.blocking) for result in results] == [("webui deps", True)]
        assert commands == []


def _write(root: Path, path: str, content: str) -> None:
    (root / path).write_bytes(content.encode("utf-8"))


@pytest.mark.parametrize(
    ("content", "blocking"),
    [
        ("Label `Waiting …` stays literal.", False),
        ("A dash — in prose.", True),
        ("## References\n\n- Adding -> `map/missing.md`", True),
    ],
    ids=["literal in code span", "prose dash", "missing reference"],
)
def test_domain_map_content_checks(tmp_path: Path, content: str, blocking: bool) -> None:
    path = f"{commit_check.domain_maps.MAPS_DIR}/map.md"
    (tmp_path / path).parent.mkdir(parents=True)
    _write(tmp_path, path, f"# Map\n\n{content}\n")

    (result,) = commit_check.check_domain_maps(tmp_path, [path])

    assert result.blocking is blocking


def test_staged_domain_maps_only_warn_for_files_that_grow_over_budget(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    maps = commit_check.domain_maps
    for name in ("ROOT_BUDGET", "PROJECT_BUDGET", "GLOSSARY_BUDGET"):
        monkeypatch.setattr(maps, name, 60)
    growing = [f"{maps.MAPS_DIR}/growing.md", maps.INDEX_FILE, maps.GLOSSARY_FILE]
    shrinking = f"{maps.MAPS_DIR}/shrinking.md"
    (repo / maps.MAPS_DIR).mkdir(parents=True)
    for path in growing:
        _write(repo, path, "# Map\n")
    _write(repo, shrinking, "# Map\n" + "x" * 90 + "\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "maps")
    for path in [*growing, shrinking]:
        _write(repo, path, "# Map\n" + "x" * 80 + "\n")
    _git(repo, "add", ".")

    assert commit_check.main(repo) == 0
    report = capsys.readouterr().out
    assert "over size budget" in report
    for path in growing:
        assert path in report
    assert shrinking not in report

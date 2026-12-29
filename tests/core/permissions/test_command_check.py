"""Contract tests of ``CommandChecker``: what a restricted command line may run, and its analyzer.

Most cases decide a fixed plan from ``FakeAnalyzer``; the Tools' own tests show
where each refusal reaches the Agent. A few cases run the real analysis (bash in
process everywhere, PowerShell where its helper can start) to show the checker
and the analysis agree on the plan's shape.
"""

from __future__ import annotations

import os
import shutil
import sys
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import Literal

import pytest
import pytest_asyncio

from core.permissions import (
    BoundaryContext,
    CommandChecker,
    PermissionBoundary,
    PermissionCeiling,
    PermissionGrant,
    normalize_permission_rules,
)
from core.permissions.commands.commands import CommandAnalyzer, PlannedPathAccess, UnresolvedElement
from tests.core.permissions.command_check_support import (
    UNAVAILABLE,
    FakeAnalyzer,
    fake_checker,
    plan,
)
from tests.directory_links import link_directory

PORT = 22333


# Restricts something unrelated, so vBot's own CLI and server are protected.
RESTRICTED: dict[str, object] = {"deny": ["Shell(never-run-this *)"]}


def boundary(
    work: Path, rules: dict[str, object], *, ceiling: dict[str, object] | None = None
) -> PermissionBoundary:
    context = BoundaryContext(
        workdir=work,
        home=work / "home",
        data_dir=work.parent / "data",
        credential_paths=((work.parent / "data" / "runtime").as_posix(),),
        loopback_port=PORT,
        own_hosts=("192.168.1.20",),
    )
    ceilings: tuple[PermissionCeiling, ...] = ()
    if ceiling is not None:
        parent = PermissionBoundary.build(normalize_permission_rules(ceiling), context)
        stored = parent.ceiling(source="parent")
        assert stored is not None
        ceilings = (PermissionCeiling.from_ceiling_dict(stored.to_ceiling_dict()),)
    return PermissionBoundary.build(normalize_permission_rules(rules), context, ceilings=ceilings)


@pytest.mark.parametrize(
    ("rules", "ceiling", "commands", "reason"),
    [
        pytest.param(
            {"commands": "listed", "allow": ["Shell(git *)"]},
            {"commands": "listed", "allow": ["Shell(git status)"]},
            ("git log",),
            "not_permitted",
            id="every-listing-layer-must-allow",
        ),
        pytest.param(
            {"commands": "listed", "allow": ["Shell(git *)"]},
            {"commands": "listed", "allow": ["Shell(git status)"]},
            ("git status",),
            None,
            id="allowed-by-every-layer",
        ),
        pytest.param(
            {},
            {"deny": ["Shell(npm publish *)"]},
            ("npm publish",),
            "deny_rule",
            id="inherited-deny",
        ),
        pytest.param(
            RESTRICTED, None, ("vbot.ps1 agent list",), "protected_location", id="vbot-script"
        ),
        pytest.param(
            RESTRICTED,
            None,
            (f"curl ws://[::1]:{PORT}/live",),
            "protected_location",
            id="host-port-word",
        ),
        pytest.param(
            RESTRICTED,
            None,
            (f"curl -X POST 192.168.1.20:{PORT}/api/rpc",),
            "protected_location",
            id="lan-address-port-word",
        ),
        pytest.param(RESTRICTED, None, (f"curl localhost:{PORT + 1}",), None, id="other-port"),
        pytest.param(
            RESTRICTED,
            None,
            (f"nc localhost 0{PORT}",),
            "protected_location",
            id="padded-separate-port",
        ),
        pytest.param(
            RESTRICTED,
            None,
            (f"client 127.0.0.1:00{PORT}",),
            "protected_location",
            id="padded-port",
        ),
        pytest.param(RESTRICTED, None, (f"client localhost:0{PORT}1",), None, id="longer-port"),
    ],
)
@pytest.mark.asyncio
async def test_command_decisions(
    tmp_path: Path,
    rules: dict[str, object],
    ceiling: dict[str, object] | None,
    commands: tuple[str, ...],
    reason: str | None,
) -> None:
    checker = fake_checker(FakeAnalyzer(plan(*commands)))

    refusal = await checker.check_line(
        boundary(tmp_path, rules, ceiling=ceiling),
        " ; ".join(commands),
        shell="bash",
        cwd=tmp_path,
        env={},
        home=tmp_path,
    )

    assert (refusal.reason if refusal else None) == reason


@pytest.mark.asyncio
async def test_hard_command_refusal_precedes_missing_access(tmp_path: Path) -> None:
    outside = tmp_path.parent / "outside"
    analyzer = FakeAnalyzer(
        plan(
            "cat file",
            reads=(outside,),
            unresolved=(UnresolvedElement("command", "eval", "it is computed"),),
        )
    )
    checker = fake_checker(analyzer)
    restricted = boundary(tmp_path, {"read": "work_area"})
    plan_result, decision = await checker.prepare_line(
        restricted, "cat file; eval $x", shell="bash", cwd=tmp_path, env={}, home=tmp_path
    )
    assert plan_result is not None
    assert {item.reason for item in decision.refusals} == {"not_permitted", "unanalyzable"}
    refusal = await checker.check_line(
        restricted, "cat file; eval $x", shell="bash", cwd=tmp_path, env={}, home=tmp_path
    )
    assert refusal is not None and refusal.reason == "unanalyzable"


@pytest.mark.parametrize(
    ("command", "cwd_in_checkout", "python_path", "reason"),
    [
        pytest.param(
            "python {root}/cli/main.py agent list",
            False,
            None,
            "protected_location",
            id="cli-script",
        ),
        pytest.param(
            "python cli/main.py agent list",
            True,
            None,
            "protected_location",
            id="relative-cli-script",
        ),
        pytest.param(
            "python -m cli.main agent list", True, None, "protected_location", id="cli-module"
        ),
        pytest.param(
            "python -m cli.main agent list", False, None, "protected_location", id="editable-cli"
        ),
        pytest.param(
            "python -Imserver.main", False, None, "protected_location", id="editable-server"
        ),
        pytest.param(
            "python -IW ignore -m cli.main",
            False,
            None,
            "protected_location",
            id="clustered-value-option",
        ),
        pytest.param("uv run --module cli.main", False, None, "protected_location", id="uv-module"),
        pytest.param("python tools/build.py", True, None, None, id="other-script"),
        pytest.param("python tools/build.py -m cli.main", False, None, None, id="script-argument"),
        pytest.param(
            '"{root}/.venv/Scripts/python.exe" -m cli agent list',
            False,
            None,
            "protected_location",
            id="checkout-interpreter",
        ),
        pytest.param(
            'env "{root}/.venv/Scripts/python.exe" -mserver.main',
            False,
            None,
            "protected_location",
            id="wrapped-checkout-interpreter",
        ),
        pytest.param(
            "python -m cli agent list",
            False,
            "{root}",
            "protected_location",
            id="pythonpath-checkout",
        ),
        pytest.param(
            "python -m cli agent list",
            False,
            "../vbot",
            "protected_location",
            id="relative-pythonpath",
        ),
        pytest.param(
            "python -m cli agent list",
            False,
            "{other}",
            "protected_location",
            id="unrelated-pythonpath",
        ),
        pytest.param("python -m compileall .", False, "{root}", None, id="unrelated-module"),
        pytest.param(
            "PYTHONPATH={root} python -m cli agent list",
            False,
            None,
            "protected_location",
            id="changed-pythonpath",
        ),
        pytest.param(
            "env PYTHONPATH={root} python -m cli agent list",
            False,
            None,
            "protected_location",
            id="wrapped-changed-pythonpath",
        ),
    ],
)
@pytest.mark.asyncio
async def test_vbots_own_cli_cannot_be_started(
    real_analyzer: CommandAnalyzer,
    tmp_path: Path,
    command: str,
    cwd_in_checkout: bool,
    python_path: str | None,
    reason: str | None,
) -> None:
    root = tmp_path / "vbot"
    work = root if cwd_in_checkout else tmp_path / "work"
    command = command.format(root=root.as_posix())
    env = (
        {}
        if python_path is None
        else {
            "PYTHONPATH": python_path.format(
                root=root.as_posix(), other=(tmp_path / "other").as_posix()
            )
        }
    )
    checker = CommandChecker(lambda: real_analyzer, vbot_root=root)

    refusal = await checker.check_line(
        boundary(work, RESTRICTED), command, shell="bash", cwd=work, env=env, home=tmp_path
    )

    assert (refusal.reason if refusal else None) == reason
    if reason == "protected_location":
        assert refusal is not None and refusal.location == "vbot_cli"


@pytest.mark.asyncio
@pytest.mark.parametrize("shell", ["bash", "powershell"])
async def test_reviewed_instance_cli_only_grants_the_bare_command(
    real_analyzer: CommandAnalyzer, tmp_path: Path, shell: Literal["bash", "powershell"]
) -> None:
    if shell == "powershell" and not _PWSH:
        pytest.skip("PowerShell not installed")
    checker = CommandChecker(lambda: real_analyzer)
    policy = boundary(tmp_path, {"commands": "listed", "deny": ["Shell(vbot agent delete *)"]})
    lookups = 0

    async def available() -> bool:
        nonlocal lookups
        lookups += 1
        return True

    for line, expected, grant in [
        ("vbot server status", set(), True),
        ("vbot agent delete other", {"deny_rule"}, True),
        ("vbot server status | vbot --version", set(), True),
        ("vbot server status > status.txt", set(), True),
        ("""vbot config set note '{"sample": "$example"}'""", set(), True),
        ("vbot config get $example", {"protected_location"}, True),
        ("vbot config get example > $example", {"protected_location", "unanalyzable"}, True),
        (
            ("$example = 'sample'; " if shell == "powershell" else "example=sample; ")
            + "vbot config get example",
            {"protected_location"},
            True,
        ),
        (
            "'sample'; vbot --version" if shell == "powershell" else "(vbot --version)",
            {"protected_location"},
            True,
        ),
        ("vbot server status | env", {"protected_location"}, True),
        ("vbot server status | other", {"protected_location", "not_permitted"}, True),
        ("python -m cli agent list", {"protected_location", "not_permitted"}, False),
        ("./vbot agent list", {"protected_location", "not_permitted"}, False),
        ("vbot.exe agent list", {"protected_location", "not_permitted"}, False),
        ("other", {"not_permitted"}, False),
    ]:
        before = lookups
        _, decision = await checker.prepare_line(
            policy,
            line,
            shell=shell,
            cwd=tmp_path,
            env={},
            home=tmp_path,
            allows_instance_cli=available,
        )
        assert {item.reason for item in decision.refusals} == expected, (line, decision)
        assert lookups == before + int(grant)


@pytest.mark.parametrize(
    ("command", "reason"),
    [
        ("python -c 'print(1)'", "unanalyzable"),
        ("python -Ic'print(1)'", "unanalyzable"),
        ("echo 1 | python -- -", "unanalyzable"),
        ("echo 1 | { python -; }", "unanalyzable"),
        ("(node) <<'JS'\n1\nJS\n", "unanalyzable"),
        ("{ node | cat; } < source", "unanalyzable"),
        ("echo 1 | bash -c 'python -'", "unanalyzable"),
        ("echo 1 | (python script.py); node", None),
        ("{ node script.js; } < data", None),
        ("python -I <<'PY'\n1\nPY\n", "unanalyzable"),
        ("echo 1 | python -i script.py", "unanalyzable"),
        ("echo 1 | python -m json.tool -", None),
        ("python script.py < data", None),
        ("echo 1 | python --version", None),
        ("node --import tools/setup.mjs --eval='1'", "unanalyzable"),
        ("node -p '1 + 1'", "unanalyzable"),
        (f'''node -e "new URL('http://localhost:{PORT}/')"''', "protected_location"),
        (f"curl http://localhost:{PORT}/; node -e '1'", "protected_location"),
        ("node --input-type=module <<< '1'", "unanalyzable"),
        ("node -- - < data", "unanalyzable"),
        ("echo 1 | node --check", None),
        ("echo 1 | node script.js -", None),
        ("node tools/build.js -e literal", None),
        ("node", None),
        ("node --version", None),
        ("node --help", None),
        (
            "node --experimental-vm-modules --test --test-name-pattern sample "
            "tools/a.js tools/b.js",
            None,
        ),
        ("node --unclassified-mode input", "unanalyzable"),
        ("node inspect target", "unanalyzable"),
        ("BASH_ENV=setup.sh bash -c 'echo ok'", "unanalyzable"),
        ("env NODE_OPTIONS=--trace-warnings node --version", "unanalyzable"),
        ("env ComSpec=custom node --version", "unanalyzable" if sys.platform == "win32" else None),
    ],
)
@pytest.mark.asyncio
async def test_restricted_commands_refuse_unchecked_inline_code_and_startup_hooks(
    real_analyzer: CommandAnalyzer, tmp_path: Path, command: str, reason: str | None
) -> None:
    checker = CommandChecker(lambda: real_analyzer)

    checked, decision = await checker.prepare_line(
        boundary(tmp_path, RESTRICTED),
        command,
        shell="bash",
        cwd=tmp_path,
        env={},
        home=tmp_path,
    )

    assert (decision.refusals[0].reason if decision.refusals else None) == reason
    if reason == "protected_location":
        refusal = decision.refusals[0]
        assert refusal.location == "vbot_server"
        assert bool(refusal.hint) is command.startswith("node -e")
    if command.startswith("node tools/build.js"):
        assert checked and ("read", tmp_path / "tools/build.js") in {
            (access.kind, access.path) for access in checked.paths
        }
    if command.startswith("node --experimental-vm-modules"):
        assert checked and {tmp_path / "tools/a.js", tmp_path / "tools/b.js"} <= {
            access.path for access in checked.paths if access.kind == "read"
        }


@pytest.mark.asyncio
async def test_the_analyzer_starts_on_the_first_restricted_check_and_ends_with_the_checker(
    tmp_path: Path,
) -> None:
    analyzer = FakeAnalyzer(plan("ls"))
    created: list[FakeAnalyzer] = []

    def factory() -> FakeAnalyzer:
        created.append(analyzer)
        return analyzer

    checker = CommandChecker(factory)  # type: ignore[arg-type]
    restricted = boundary(tmp_path, RESTRICTED)

    unrestricted = await checker.check_line(
        PermissionBoundary.UNRESTRICTED, "ls", shell="bash", cwd=tmp_path, env={}, home=tmp_path
    )
    assert unrestricted is None and created == []
    for _ in range(2):
        assert (
            await checker.check_line(
                restricted, "ls", shell="bash", cwd=tmp_path, env={}, home=tmp_path
            )
            is None
        )
    assert created == [analyzer]

    analyzer.result = UNAVAILABLE
    failed = await checker.check_line(
        restricted, "ls", shell="bash", cwd=tmp_path, env={}, home=tmp_path
    )
    assert failed is not None and failed.reason == "unanalyzable" and failed.retryable
    assert "If the task needs this access" not in failed.message("bash")

    await checker.aclose()
    assert analyzer.closed
    closed = await checker.check_line(
        restricted, "ls", shell="bash", cwd=tmp_path, env={}, home=tmp_path
    )
    assert closed is not None and closed.reason == "unanalyzable"


@pytest.mark.parametrize("workdir_parameter", [True, False])
@pytest.mark.asyncio
async def test_an_unknown_folder_suggests_workdir_only_where_the_tool_takes_it(
    tmp_path: Path, workdir_parameter: bool
) -> None:
    unknown = UnresolvedElement("cwd", "$d", "the folder is computed when it runs")
    checker = fake_checker(FakeAnalyzer(plan("cd", unresolved=[unknown])))

    refusal = await checker.check_line(
        boundary(tmp_path, {"read": "work_area", "write": "work_area"}),
        "cd $d",
        shell="bash",
        cwd=tmp_path,
        env={},
        home=tmp_path,
        workdir_parameter=workdir_parameter,
    )

    assert refusal is not None and not refusal.retryable
    assert refusal.hint == (
        "Change into folders by their literal path, or pass the folder as workdir."
        if workdir_parameter
        else "Change into folders by their literal path."
    )


@pytest.mark.asyncio
async def test_a_terminal_program_is_checked_as_one_command(tmp_path: Path) -> None:
    analyzer = FakeAnalyzer(plan("ssh prod"))
    checker = fake_checker(analyzer)

    refusal = await checker.check_argv(
        boundary(tmp_path, {"deny": ["Shell(ssh *)"]}),
        ["ssh", "prod"],
        cwd=tmp_path,
        env={},
        home=tmp_path,
    )

    assert refusal is not None and refusal.rule == "Shell(ssh *)"
    assert analyzer.argvs == [(("ssh", "prod"), tmp_path)]


_PWSH = shutil.which("pwsh")


@pytest_asyncio.fixture(scope="module")
async def real_analyzer() -> AsyncIterator[CommandAnalyzer]:
    """One analyzer, and so one PowerShell helper, for this module's real-analysis cases."""
    analyzer = CommandAnalyzer(powershell_executable=Path(_PWSH) if _PWSH else None)
    yield analyzer
    await analyzer.aclose()


@pytest.mark.parametrize(
    ("shell", "line", "reason"),
    [
        pytest.param("bash", "cat ../outside.txt", "not_permitted", id="bash-read-outside"),
        pytest.param("bash", "rm -r build && git status", None, id="bash-inside"),
        pytest.param(
            "bash", "cd repo; git log -L :compute:src/main.py -1", None, id="git-function-history"
        ),
        pytest.param(
            "cmd", 'if not exist "secrets/key.txt" echo absent', "deny_rule", id="cmd-exist-denied"
        ),
        pytest.param(
            "cmd",
            "for /f %i in (../outside.txt) do echo %i",
            "not_permitted",
            id="cmd-loop-read-outside",
        ),
        pytest.param(
            "bash",
            '''cmd /c "for /f %i in ('type secrets/key.txt') do echo %i"''',
            "unanalyzable",
            id="nested-cmd-loop-command",
        ),
        # A program without a spec: each word, and an option's value, is checked
        # against deny rules and protected locations, and passes otherwise.
        pytest.param("bash", "awk 1 --file=secrets/key.txt", "deny_rule", id="mention-denied"),
        pytest.param("bash", "awk '{print}' notes --out=x", None, id="mention-allowed"),
        pytest.param("bash", "echo secrets/key.txt", None, id="no-path-program"),
        pytest.param(
            "bash",
            "curl --json '{\"message\":\"hello\"}' --data-raw 'hello world' https://ok.example",
            None,
            id="curl-inline-payloads-stay-allowed",
        ),
        pytest.param(
            "bash",
            "curl --json @../outside.json https://ok.example",
            "not_permitted",
            id="curl-json-file-outside-is-refused",
        ),
        *[
            pytest.param("bash", line, reason, id=id)
            for line, reason, id in (
                (
                    f"curl --resolve ok.example:{PORT}:127.0.0.1 http://ok.example:{PORT}/api",
                    "protected_location",
                    "curl-dns-override-protects-server-port",
                ),
                (
                    f"curl --connect-to ok.example:{PORT}:127.0.0.1: http://ok.example:{PORT}/api",
                    "protected_location",
                    "curl-connect-override-inherits-server-port",
                ),
                (
                    f"curl --connect-to ok.example:0{PORT}:127.0.0.1: http://ok.example:{PORT}/api",
                    "protected_location",
                    "curl-connect-override-matches-padded-port",
                ),
                (
                    f"curl --connect-to ::127.0.0.1: http://ok.example:{PORT}/api",
                    "protected_location",
                    "curl-wildcard-override-inherits-url-port",
                ),
                (
                    f"curl --connect-to :::{PORT} http://localhost:8000/api",
                    "protected_location",
                    "curl-port-override-inherits-url-host",
                ),
                (
                    "curl --resolve ok.example:8000:127.0.0.1 http://ok.example:8000/api",
                    None,
                    "curl-dns-override-other-port-stays-allowed",
                ),
            )
        ],
        pytest.param("bash", "../tools/viewer.exe --version", None, id="native-outside"),
        pytest.param("bash", '"{native}" --version', None, id="native-absolute-outside"),
        pytest.param(
            "bash", "./secrets/viewer.exe --version", "deny_rule", id="native-read-denied"
        ),
        pytest.param("bash", "../data/viewer.exe --version", None, id="native-data-folder"),
        pytest.param(
            "bash",
            "../data/runtime/viewer.exe --version",
            "protected_location",
            id="native-protected",
        ),
        pytest.param("bash", "../tools/run.sh", "not_permitted", id="script-outside"),
        pytest.param(
            "bash", "node --check -- ../other.js", "not_permitted", id="node-script-outside"
        ),
        *[
            pytest.param(
                "powershell",
                line,
                reason,
                id=id,
                marks=pytest.mark.skipif(
                    sys.platform != "win32" or _PWSH is None, reason="PowerShell's own parser"
                ),
            )
            for line, reason, id in (
                (
                    "Start-BitsTransfer -Source https://ok.example/secrets",
                    "deny_rule",
                    "bits-implicit-destination-checks-children",
                ),
                (
                    "Start-BitsTransfer -Source https://ok.example/secrets -Destination .",
                    "deny_rule",
                    "bits-explicit-directory-checks-children",
                ),
                (
                    "Start-BitsTransfer -Source https://ok.example/file -Destination out/file",
                    None,
                    "bits-destination-outside-denied-subtree-stays-allowed",
                ),
                ("pytest -q | Select-String passed", None, "native-output-is-text"),
                (
                    "$lines=git diff -- src; $lines | Select-String fix -Context 1,2 | "
                    "Select-Object -First 10",
                    None,
                    "immediately-searched-native-output-is-text",
                ),
                (
                    "$lines=git diff -- src; $lines[0]=Get-Item a; "
                    "$lines | Select-String fix -Context 1,2",
                    "unanalyzable",
                    "modified-native-output-can-contain-file-objects",
                ),
                (r'rg "prefix\"label" src', "unanalyzable", "misquoted-pattern"),
                (r'rg "prefix\"value\":" src', "unsafe_form", "misquoted-pattern-bound-as-path"),
                (r'rg "word|leading \"/\"|suffix" src', "unsafe_form", "misquoted-network-path"),
                (r"rg pattern './notes.txt:label'", "unsafe_form", "literal-stream-path"),
                ("Get-ChildItem (", "unanalyzable", "incomplete-powershell"),
                ("pytest -q | Remove-Item", "unanalyzable", "native-output-is-not-a-file-list"),
                (
                    "$s=Get-Content a.txt -Raw; $s=$s.Replace('a','b'); Set-Content a.txt $s",
                    None,
                    "string-replacement-inside",
                ),
                (
                    "(Get-Item a.txt).Replace('../outside.txt', 'backup.txt')",
                    "not_permitted",
                    "file-replacement-outside",
                ),
                ("gh api /repos/owner/repo/pulls", None, "route-is-not-a-host-read"),
                ("rg '/api/rpc' src", None, "search-pattern-is-not-a-file"),
                (
                    "$p='src/a.txt'; if (Test-Path $p) { Get-Content $p }",
                    None,
                    "conditional-constant-inside",
                ),
                (
                    "$p='../outside.txt'; if (Test-Path $p) { Get-Content $p }",
                    "not_permitted",
                    "conditional-constant-outside",
                ),
                (
                    "$p=Join-Path .. outside.txt; Set-Content $p x",
                    "not_permitted",
                    "joined-path-outside",
                ),
                (
                    "$c='Remove-Item'; & $c ../outside.txt",
                    "not_permitted",
                    "constant-cmdlet-outside",
                ),
                (
                    "foreach ($p in 'src/a','../outside.txt') { Set-Content $p x }",
                    "not_permitted",
                    "literal-loop-outside",
                ),
                (
                    "Get-ChildItem src | ForEach-Object { Get-Content $_.FullName }",
                    None,
                    "listing-loop-inside",
                ),
                (
                    "$files = Get-ChildItem .; foreach ($f in $files) { Get-Content $f.FullName }",
                    "deny_rule",
                    "assigned-listing-still-checks-denied-children",
                ),
                (
                    "$item=Get-Item -LiteralPath '[s]ecrets'; Get-Content $item.FullName",
                    "unanalyzable",
                    "path-can-expand-a-literal-item-name",
                ),
                (
                    "$item=Get-Item -LiteralPath '[s]ecrets'; "
                    "Get-Content -LiteralPath $item.FullName",
                    None,
                    "literal-consumer-keeps-the-original-name",
                ),
                (
                    "$files=Get-ChildItem -LiteralPath '[s]ecrets'; "
                    "foreach ($f in $files) { Get-Content $f.FullName }",
                    "unanalyzable",
                    "path-can-expand-a-literal-parent-folder",
                ),
                *(
                    (
                        "$files=Get-ChildItem src; $files | ForEach-Object { "
                        "switch (Get-ChildItem .) { default { Get-Content "
                        + var
                        + ".FullName } } }",
                        "unanalyzable",
                        f"switch-rebinds-{var}",
                    )
                    for var in ("$_", "$PSItem")
                ),
                (
                    "$files = Get-ChildItem src; "
                    "foreach ($f in $files) { Set-Content $f.FullName x }",
                    "unanalyzable",
                    "assigned-listing-only-proves-reads",
                ),
                (
                    "Get-ChildItem secrets | ForEach-Object { Get-Content $_.FullName }",
                    "deny_rule",
                    "listing-loop-denied",
                ),
                (
                    "Get-ChildItem src -Recurse | Select-Object "
                    "@{n='name';e={$_.FullName.Replace((Get-Location).Path + '\\','')}}, "
                    "@{n='lines';e={(Get-Content $_.FullName).Length}}",
                    None,
                    "calculated-property-reads-the-listed-files",
                ),
                (
                    "(Get-Item src/a,src/b).FullName | ForEach-Object { Get-Content $_ }; "
                    "Get-ChildItem src | Select-Object -ExpandProperty FullName | "
                    "ForEach-Object { rg pattern $_ }; "
                    "rg pattern (Get-ChildItem '{work}/src').FullName",
                    None,
                    "file-name-projections-remain-bounded",
                ),
                *(
                    (
                        f"rg pattern (Get-ChildItem '{{work}}/src/{pattern}').FullName",
                        "unanalyzable",
                        f"computed-wildcard-directory-{label}",
                    )
                    for label, pattern in (
                        ("star", "part*"),
                        ("question-mark", "part?"),
                        ("bracket", "part[ab]"),
                    )
                ),
                (
                    "$files='src/a','secrets/b'; foreach ($f in $files) { Get-Content $f }",
                    "deny_rule",
                    "literal-list-reads-check-every-file",
                ),
                (
                    "$files = @(\n 'src/a', 'src/b', 'src/c'\n)\n"
                    "foreach ($f in $files) { if (-not (Test-Path $f)) { $f } }",
                    None,
                    "assigned-array-of-literal-paths",
                ),
                (
                    "$files='src/a','src/b'; foreach ($f in $files) { "
                    'Write-Output "=== $($f.Substring(0,3))"; Get-Content $f }',
                    None,
                    "printing-a-heading-keeps-the-literal-list",
                ),
                (
                    "$files=@('src/a','secrets/b'); foreach ($f in $files) { "
                    "rg term $f | Select-Object -First 10 }",
                    "deny_rule",
                    "slicing-search-results-still-checks-every-path",
                ),
                (
                    "$files=@('src/a'); foreach ($f in $files) { "
                    "if (Test-Path $f) { Get-Content -Raw $f } }",
                    None,
                    "one-literal-in-an-assigned-array",
                ),
                (
                    "$files=@('secrets/a'); foreach ($f in $files) { Get-Content $f }",
                    "deny_rule",
                    "one-literal-in-an-assigned-array-still-needs-read-access",
                ),
                (
                    "foreach ($f in 'a','b') { Get-Content \"src/$f\" }; "
                    "$names='a','b'; foreach ($n in $names) { Get-Content \"src/$($n).txt\" }",
                    None,
                    "interpolated-loop-names-inside",
                ),
                (
                    "$names='src/a','secrets/b'; foreach ($n in $names) { "
                    '$p="./$n.txt"; if (Test-Path $p) { Get-Content $p } }',
                    "deny_rule",
                    "loop-local-path-keeps-every-denied-target",
                ),
                (
                    "foreach ($f in 'src/a','secrets/b') { Get-Content \"./$f\" }",
                    "deny_rule",
                    "interpolated-loop-checks-every-name",
                ),
                (
                    "foreach ($f in 'src/a','secrets/b') { Get-Content \"./$($f)\" }",
                    "deny_rule",
                    "interpolated-subexpression-checks-every-name",
                ),
                (
                    "foreach ($f in 'a','b') { Get-Content \"src/$($f; $other)\" }",
                    "unanalyzable",
                    "interpolated-subexpression-with-other-output",
                ),
                (
                    "foreach ($f in 'a','../../outside') { Set-Content \"src/$f\" x }",
                    "not_permitted",
                    "interpolated-loop-leaves-the-folder",
                ),
                (
                    "foreach ($f in 'a',$other) { Get-Content \"src/$f\" }",
                    "unanalyzable",
                    "interpolated-loop-over-a-computed-name",
                ),
                (
                    "foreach ($f in 'a','b') { $f='../../x'; Get-Content \"src/$f\" }",
                    "unanalyzable",
                    "interpolated-loop-with-a-reassigned-name",
                ),
                (
                    "$files=@('src/a','secrets/b','src/c'); "
                    "foreach ($f in $files) { Get-Content $f }",
                    "deny_rule",
                    "assigned-array-checks-interior-paths",
                ),
                (
                    "'src/a','secrets/b' | ForEach-Object { "
                    'Get-Content "./$_" | Select-String word }',
                    "deny_rule",
                    "searching-loop-text-keeps-every-path-check",
                ),
                (
                    "$files='src/a','secrets/b'; rg word $files",
                    "deny_rule",
                    "direct-native-list-checks-every-path",
                ),
                *(
                    (
                        f"$files=@({items}); foreach ($f in $files) {{ Get-Content $f }}",
                        "unanalyzable",
                        f"unproven-array-{label}",
                    )
                    for label, items in (
                        ("dynamic", "'src/a',$other"),
                        ("single-expression", "$other"),
                        ("additional-output", "'src/a','src/b'; $other"),
                        ("redirected", "'src/a','src/b' > out"),
                    )
                ),
                (
                    "$files='src/a','src/b'; $copy=$files; "
                    "foreach ($f in $files) { Get-Content $f }",
                    "unanalyzable",
                    "an-aliased-array-is-not-an-immutable-path-list",
                ),
                (
                    "$files=@('src/a','src/b'); $files[0]='other'; "
                    "foreach ($f in $files) { Get-Content $f }",
                    "unanalyzable",
                    "mutated-array-is-not-an-immutable-path-list",
                ),
                (
                    "$names='alpha','beta'; "
                    "$names | ForEach-Object { Test-Path ('Variable:' + $_) }",
                    None,
                    "variable-drive-existence-only",
                ),
                (
                    "$names='alpha','beta'; $names | ForEach-Object { Test-Path ('src/' + $_) }",
                    "unanalyzable",
                    "variable-drive-proof-does-not-apply-to-files",
                ),
                (
                    "$names='alpha','beta'; "
                    'foreach ($name in $names) { Test-Path "Variable:$name" }',
                    None,
                    "interpolated-variable-drive-existence",
                ),
                (
                    '$p=Join-Path (Get-Location) src; Copy-Item a "$p/b"; '
                    "Get-Content (Join-Path (Get-Location) src/a)",
                    None,
                    "current-location-remains-a-checked-path",
                ),
                (
                    '$p=Join-Path (Get-Location) secrets; Copy-Item a "$p/b"',
                    "deny_rule",
                    "current-location-join-reaches-denied-child",
                ),
                (
                    "Get-ChildItem src | Select-Object -First",
                    "unanalyzable",
                    "missing-select-count",
                ),
            )
        ],
        # curl.exe on Windows requests fass.at for this name, other programs xn--fa-hia.at.
        pytest.param("bash", "curl -s https://faß.at/", "deny_rule", id="host-a-program-reads"),
        pytest.param(
            "powershell",
            "Set-Content -Path ..\\outside.txt -Value x",
            "not_permitted",
            id="powershell-write-outside",
            marks=pytest.mark.skipif(
                sys.platform != "win32" or _PWSH is None, reason="PowerShell's own parser"
            ),
        ),
    ],
)
@pytest.mark.asyncio
async def test_real_analysis_reaches_the_same_decisions(
    real_analyzer: CommandAnalyzer, tmp_path: Path, shell: str, line: str, reason: str | None
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    line = line.replace("{work}", work.as_posix()).replace(
        "{native}", (tmp_path / "tools" / "viewer.exe").as_posix()
    )
    checker = CommandChecker(lambda: real_analyzer)
    rules: dict[str, object] = {
        "read": "work_area",
        "write": "work_area",
        "deny": ["Read({workdir}/secrets/**)", "Web(fass.at)"],
    }
    refusal = await checker.check_line(
        boundary(work, rules),
        line,
        shell=shell,  # type: ignore[arg-type]
        cwd=work,
        env={},
        home=tmp_path,
    )

    assert (refusal.reason if refusal else None) == reason
    if line in (r'rg "prefix\"label" src', "Get-ChildItem ("):
        assert refusal and "line 1, column " in (refusal.detail or "")
        assert ("backtick" in (refusal.hint or "")) == line.startswith("rg")
    if line.endswith("Select-Object -First"):
        assert refusal is not None and "-First" in (refusal.detail or "")
        assert "count" in (refusal.hint or "")
    if reason == "unsafe_form" and line.startswith("rg "):
        assert refusal is not None
        assert ("backtick" in (refusal.hint or "")) == ('\\"' in line)


@pytest.mark.skipif(sys.platform != "win32" or _PWSH is None, reason="PowerShell's own parser")
@pytest.mark.asyncio
async def test_shell_deny_matches_native_children_and_powershell_aliases(
    real_analyzer: CommandAnalyzer, tmp_path: Path
) -> None:
    checker = CommandChecker(lambda: real_analyzer)
    rules = boundary(tmp_path, {"deny": ["Shell(rm *)"]})
    for line in ("fd . src -x rm '{}'", "rm.exe target", "Remove-Item target"):
        refusal = await checker.check_line(
            rules, line, shell="powershell", cwd=tmp_path, env={}, home=tmp_path
        )
        assert refusal is not None and refusal.reason == "deny_rule", line


@pytest.mark.skipif(sys.platform != "win32" or _PWSH is None, reason="PowerShell's own parser")
@pytest.mark.asyncio
async def test_powershell_search_refusals_distinguish_syntax_and_binding_errors(
    real_analyzer: CommandAnalyzer, tmp_path: Path
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    checker = CommandChecker(lambda: real_analyzer)
    policy = boundary(work, {"read": "work_area", "write": "work_area"})

    async def assess(line: str):
        return await checker.check_line(
            policy, line, shell="powershell", cwd=work, env={}, home=work
        )

    misquoted = await assess(r'rg -n "alpha|beta|\"\\*\"" first.txt second.txt')
    assert misquoted is not None and misquoted.reason == "protected_location"
    assert misquoted.hint

    trailing_quote = await assess(r'rg -n "alpha|\"label\.(a|b)\"" src')
    assert trailing_quote is not None and trailing_quote.reason == "protected_location"
    assert "backtick" in (trailing_quote.hint or "")

    split = await assess(r'rg -n "start|prefix\"|other|\"label:|description\(\)" src')
    assert split is not None and split.reason == "unsafe_form"
    assert "backtick" in (split.hint or "")

    for line in (r'rg "field\": \"value" src', r"rg 'x\'value\'z:' src"):
        joined = await assess(line)
        assert joined is not None and joined.reason == "unsafe_form"
        assert joined.hint == split.hint

    stream = await assess(r'rg "field\" ./file.txt:label')
    assert stream is not None and stream.reason == "unsafe_form"
    assert stream.hint is None

    fragment = await assess(r'rg "from [\"]\$pkg/api/|to [\"]end" src')
    assert fragment is not None and fragment.reason == "unanalyzable"
    assert fragment.hint == split.hint

    separate = await assess(r'rg "prefix\" \$folder')
    assert separate is not None and separate.reason == "unanalyzable"
    assert separate.hint and separate.hint != split.hint

    unrelated = await assess(r'rg -n "start|prefix\"|other; \"label:|description\(\)" src')
    assert unrelated is not None and unrelated.reason == "unsafe_form"
    assert unrelated.hint is None

    assert await assess(r"""rg -n 'alpha|beta|"\\*"' first.txt second.txt""") is None

    brace_paths = await assess("rg term src/{first,second}.py")
    other_syntax = await assess("rg term src/(")
    assert brace_paths and other_syntax and brace_paths.reason == "unanalyzable"
    assert brace_paths.hint and brace_paths.hint != other_syntax.hint
    assert await assess("rg term src/first.py src/second.py") is None

    generic = await assess("Select-String -Pattern term -Unknown src")
    assert generic and generic.reason == "unanalyzable"
    for line in (
        "Select-String -Path src -Pattern term -Recurse",
        "git diff -- src | Select-String -Pattern term -Context2:2",
        r'Select-String -Path src -Pattern "prefix|\"label\"|suffix"',
    ):
        invalid = await assess(line)
        assert invalid and invalid.reason == "unanalyzable"
        assert invalid.hint and invalid.hint != generic.hint
    assert (
        await assess("Get-ChildItem -File -Recurse src | Select-String term -Context 2,2") is None
    )

    literal_path = await assess(r"""rg -n 'alpha|beta|\"\\*\"' '\*\'""")
    assert literal_path is not None and literal_path.reason == "protected_location"
    assert literal_path.hint is None


@pytest.mark.asyncio
async def test_node_test_files_request_only_their_exact_read(
    real_analyzer: CommandAnalyzer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    target = tmp_path / "other.test.js"
    target.touch()
    policy = boundary(work, {"read": "work_area", "write": "work_area"})
    grant = PermissionGrant(policy)
    checker = CommandChecker(lambda: real_analyzer)

    def unexpected_scan(directory: object) -> None:
        pytest.fail(f"enumerated a directory before permission: {directory}")

    monkeypatch.setattr(os, "scandir", unexpected_scan)

    async def assess(argument: str):
        _, decision = await checker.prepare_argv(
            policy, ["node", "--test", argument], cwd=work, env={}, home=work
        )
        return decision

    before = await assess("../other.test.js")
    assert before.refused
    for refusal, required in before.refused:
        assert refusal.reason == "not_permitted"
        assert required and required.access == "read" and Path(required.target) == target
        assert not required.subtree and required.glob is None
        grant.approve([required])
    assert grant.check_path(target, "read") is None
    assert (await assess("../other.test.js")).path_identities == before.path_identities

    target.unlink()
    target.mkdir()
    for argument in ("../other.test.js", "../other.test.js/*.js"):
        after = await assess(argument)
        assert any(refusal.reason == "unanalyzable" for refusal in after.refusals)
        assert before.path_identities != after.path_identities
        assert any(
            required and required.subtree and not grant.permits(required)
            for _, required in after.refused
        )


@pytest.mark.asyncio
async def test_consumed_listing_checks_links_under_the_current_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "work"
    source = work / "source"
    assets = work / "assets"
    outside = tmp_path / "other"
    protected = tmp_path / "data"
    for directory in (source, assets, outside, protected):
        directory.mkdir(parents=True)
    alias = source / "include"
    link_directory(alias, assets)
    policy = boundary(work, {"read": "work_area", "write": "work_area"})

    async def assess(folder: Path, glob: str | None = None):
        access = PlannedPathAccess(
            "read", folder, "listing", subtree=glob is None, glob=glob, enumerated=True
        )
        checker = fake_checker(FakeAnalyzer(replace(plan("list"), paths=(access,))))
        _, decision = await checker.prepare_line(
            policy, "list", shell="bash", cwd=work, env={}, home=work
        )
        return decision

    allowed = await assess(source)
    assert not allowed.refusals
    assert any(item.resolved and Path(item.resolved) == assets for item in allowed.path_identities)

    link_directory(assets / "second", protected)
    blocked = await assess(source)
    assert any(
        refusal.reason == "protected_location" and grant is None
        for refusal, grant in blocked.refused
    )
    assert not (await assess(source, glob="wanted.*")).refusals

    scans: list[Path] = []
    scandir = os.scandir

    def record(directory: Path):
        scans.append(Path(directory))
        return scandir(directory)

    monkeypatch.setattr(os, "scandir", record)
    link_directory(work / "external", outside)
    for folder in (outside, work / "external"):
        blocked = await assess(folder)
        assert any(
            refusal.reason == "unanalyzable" and grant is None for refusal, grant in blocked.refused
        )
    normal = work / "with-link"
    normal.mkdir()
    link_directory(normal / "external", outside)
    blocked = await assess(normal)
    assert any(
        refusal.reason == "unanalyzable" and grant is None for refusal, grant in blocked.refused
    )
    assert scans == [normal]


@pytest.mark.parametrize(
    ("line", "deny", "reason"),
    [
        pytest.param("git rm secrets/key.pem", True, "deny_rule", id="rm-denied"),
        pytest.param("git checkout -- secrets", True, "deny_rule", id="checkout-folder-denied"),
        pytest.param("git mv secrets/key.pem k", True, "deny_rule", id="mv-denied"),
        pytest.param(
            "git checkout -- .claude/settings.json",
            False,
            "protected_location",
            id="checkout-rule-file",
        ),
        pytest.param("git restore .", False, None, id="restore-folder-may-update-rule-files"),
        pytest.param("git apply fix.patch", False, None, id="apply-may-update-rule-files"),
        pytest.param("git checkout -- .", True, None, id="checkout-folder-with-a-deny-below"),
        pytest.param("git reset --hard", True, None, id="reset-hard-with-a-deny-below"),
        pytest.param("git -C sub stash pop", True, None, id="stash-from-a-subfolder"),
        pytest.param("git pull", True, None, id="pull-with-a-deny-below"),
        pytest.param("git switch main", False, None, id="switch-may-update-rule-files"),
        pytest.param("git clean -fdx", False, "protected_location", id="clean-folder"),
        pytest.param("git stash -u", True, "protected_location", id="stash-untracked"),
        pytest.param("git rm -r .", True, "protected_location", id="rm-folder"),
        pytest.param("git restore '*.pem'", True, "protected_location", id="wildcard-pathspec"),
        pytest.param("git restore --staged secrets/key.pem", True, None, id="index-only"),
        pytest.param("git diff -- secrets", "read", "deny_rule", id="diff-denied"),
        pytest.param("git add secrets", "read", "deny_rule", id="add-reads"),
        pytest.param("git add .", "read", None, id="add-folder-like-add-all"),
        pytest.param("git add -A", "read", None, id="add-all"),
        pytest.param("git diff .", "read", None, id="diff-folder-like-pathless-diff"),
        pytest.param("git grep foo", "read", "deny_rule", id="grep-prints-contents"),
        pytest.param("git -C sub cat-file -p :secrets/k", "read", "deny_rule", id="index-path"),
        pytest.param("git ls-files secrets", "read", "deny_rule", id="ls-files-denied"),
        pytest.param("git diff --stat", "read", None, id="pathless-diff"),
        pytest.param("git show HEAD:secrets/k", "read", None, id="history-unchecked"),
    ],
)
@pytest.mark.asyncio
async def test_git_reads_and_changes_what_its_paths_or_work_tree_reach(
    real_analyzer: CommandAnalyzer,
    tmp_path: Path,
    line: str,
    deny: bool | str,
    reason: str | None,
) -> None:
    # deny: an Edit deny of secrets, or a Read deny with "read".
    work = tmp_path / "work"
    (work / ".git").mkdir(parents=True)
    (work / "sub").mkdir()
    context = BoundaryContext(
        workdir=work,
        home=tmp_path / "home",
        data_dir=tmp_path / "data",
        rule_files=(work / ".claude" / "settings.json", work / ".claude" / "settings.local.json"),
    )
    rules: dict[str, object] = {"read": "work_area", "write": "work_area"}
    if deny:
        rules["deny"] = [
            "Read({workdir}/secrets/**)" if deny == "read" else "Edit({workdir}/secrets/**)"
        ]
    checker = CommandChecker(lambda: real_analyzer)

    refusal = await checker.check_line(
        PermissionBoundary.build(normalize_permission_rules(rules), context),
        line,
        shell="bash",
        cwd=work,
        env={},
        home=tmp_path,
    )

    assert (refusal.reason if refusal else None) == reason


@pytest.mark.parametrize("ancestor_repository", [True, False])
@pytest.mark.parametrize("line", ["git reset --hard", "git init; git checkout -b task"])
@pytest.mark.parametrize(
    "shell",
    [
        "bash",
        pytest.param(
            "powershell",
            marks=pytest.mark.skipif(_PWSH is None, reason="PowerShell's own parser needs pwsh"),
        ),
    ],
)
@pytest.mark.asyncio
async def test_an_unresolved_work_tree_root_explains_the_preflight_limit(
    real_analyzer: CommandAnalyzer,
    tmp_path: Path,
    ancestor_repository: bool,
    line: str,
    shell: str,
) -> None:
    if ancestor_repository:
        (tmp_path / ".git").mkdir()
    work = tmp_path / "work"
    work.mkdir()
    checker = CommandChecker(lambda: real_analyzer)

    refusal = await checker.check_line(
        boundary(work, {"read": "work_area", "write": "work_area"}),
        line,
        shell=shell,  # type: ignore[arg-type]
        cwd=work,
        env={},
        home=tmp_path,
    )

    # No command ran. An unreadable ancestor is not evidence that Git would
    # change it; the same preflight cannot see a repository created later.
    assert refusal is not None and refusal.reason == "unanalyzable"
    assert refusal.target == line
    assert refusal.detail is not None and work.as_posix() in refusal.detail
    assert refusal.hint is not None and "separate call" in refusal.hint
    assert not refusal.retryable

    # Once the requested repository exists, the remaining command is checked
    # against its actual root and succeeds inside the permitted folder.
    (work / ".git").mkdir()
    assert (
        await checker.check_line(
            boundary(work, {"read": "work_area", "write": "work_area"}),
            "git checkout -b task",
            shell=shell,  # type: ignore[arg-type]
            cwd=work,
            env={},
            home=tmp_path,
        )
        is None
    )

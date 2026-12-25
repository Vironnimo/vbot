"""Shell Tool dispatch, authorization and environment preparation."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import dataclasses
import errno
import logging
import os
import sys
import threading
import tomllib
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core.channels.config import ChannelConfig, EmailSettings
from core.channels.himalaya import CONFIG_KEY, mailbox_channels
from core.computers.ssh import SshDirectory, ssh_client_cwd
from core.database import write_bootstrap_marker
from core.permissions import PermissionBoundary
from core.secrets import KeyFileProtection, SecretStore
from core.secrets.agent_secrets import AgentSecrets
from core.sessions import ChatSessionManager
from core.tools import _shell_launch
from core.tools import _shell_results as shell_results
from core.tools import shell as shell_module
from core.tools.background_tasks import BACKGROUND_TASKS_TOOL_NAME, register_background_tasks_tool
from core.tools.command_manager import NotRunReason
from core.tools.model_names import SHELL_MODEL_NAME
from core.tools.process_tree import RunningProcess
from core.tools.scratch_areas import ScratchAreas
from core.tools.shell import (
    SHELL_TOOL_NAME,
    format_command_delivery,
)
from core.tools.shell_environment import CommandEnvironment
from core.tools.tools import JsonObject, ToolContext
from core.tools.update_handoff import (
    UpdateHandoffs,
    UpdateHandoffUnavailableError,
    read_update_handoff_ticket,
)
from core.utils.paths import model_path
from tests.core.permissions.command_check_support import FakeAnalyzer, plan, restricted
from tests.core.secrets.secrets_test_support import data_directory
from tests.core.tools.command_manager_helpers import (
    OWNER,
    command_harness,
)
from tests.core.tools.shell_test_support import (
    COMPANIONS,
    FakeProjects,
    Shell,
    data,
    launched,
    not_run_code,
    started_shell,
    stop_calls,
    windows_only,
)
from tests.core.tools.shell_test_support import (
    shell_fixture as shell_fixture,
)
from tests.core.tools.terminal_manager_helpers import eventually
from tests.core.tools.tools_test_support import dispatch_as_executor


@pytest.fixture
def mailbox_cleanup_threads(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    threads: list[int] = []
    accounts = shell_module.himalaya.command_accounts

    @contextlib.contextmanager
    def observe_cleanup(*args: Any, **kwargs: Any) -> Iterator[dict[str, str]]:
        with accounts(*args, **kwargs) as environment:
            yield environment
            threads.append(threading.get_ident())

    monkeypatch.setattr(shell_module.himalaya, "command_accounts", observe_cleanup)
    return threads


@pytest.mark.asyncio
async def test_himalaya_leases_only_enabled_owned_mailboxes_for_one_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mailbox_cleanup_threads: list[int]
) -> None:
    if sys.platform == "win32":
        monkeypatch.setattr(sys, "executable", str(tmp_path / "vBot.Server.exe"))
    binary = tmp_path / "bin" / "himalaya"
    monkeypatch.setattr(shell_module.himalaya_binary, "require_binary", lambda: binary)
    email = EmailSettings(
        address="one@example.org",
        username='alice "A" 🌍',
        imap_host="imap.example.org",
        smtp_host="smtp.example.org",
        smtp_port=587,
        smtp_security="starttls",
        mailbox_access=True,
    )
    first = ChannelConfig("one", "email", "agent-a", token_env_var="MAIL_1", email=email)
    channels = [
        first,
        dataclasses.replace(first, id="other", agent_id="agent-b"),
        dataclasses.replace(first, id="disabled", enabled=False),
        dataclasses.replace(first, id="missing", token_env_var="UNSET"),
        dataclasses.replace(
            first, id="private", email=dataclasses.replace(email, mailbox_access=False)
        ),
        dataclasses.replace(
            first,
            id="two",
            token_env_var="MAIL_2",
            email=dataclasses.replace(email, smtp_security="ssl", smtp_port=465),
        ),
    ]
    async with started_shell(
        tmp_path,
        mailboxes=lambda agent_id: mailbox_channels(channels, agent_id),
        credential_resolver=lambda name: "" if name == "UNSET" else f"value-of-{name}",
    ) as shell:
        context = dataclasses.replace(
            shell.context(), project_id=None, skill_env_keys=(CONFIG_KEY,)
        )
        monkeypatch.setattr(shell, "context", lambda: context)
        plain = shell.call({"command": "ordinary"})
        process = await shell.started()
        assert CONFIG_KEY not in launched(shell.launcher)[1]
        process.exit(0)
        assert (await shell.returned(plain))["ok"]

        request = {"command": "himalaya", "env_keys": [CONFIG_KEY]}
        refused = await shell.call({**request, "detached": True})
        assert refused["error"]["code"] == "invalid_arguments"
        call = shell.call({**request, "run_in_background": True})
        process = await shell.started(2)
        assert (await shell.returned(call))["ok"]
        _, environment = launched(shell.launcher, 1)
        path = next(value for key, value in environment.items() if key.upper() == "PATH")
        assert path.split(os.pathsep)[0] == str(binary.parent)
        config = Path(environment[CONFIG_KEY])
        text = config.read_text(encoding="utf-8", newline="")
        assert "\r" not in text
        accounts = tomllib.loads(text)["accounts"]
        assert set(accounts) == {"one", "two", "missing"}
        assert len([k for k in environment if k.startswith("VBOT_HIMALAYA_PASSWORD_")]) == 2
        assert "value-of-" not in text and "MAIL_1" not in text
        assert accounts["one"]["imap"]["sasl"]["plain"]["username"] == email.username
        assert accounts["one"]["smtp"]["server"] == "smtp://smtp.example.org:587"
        assert accounts["one"]["smtp"]["starttls"]
        assert accounts["two"]["smtp"]["server"] == "smtp.example.org:465"
        assert not accounts["two"]["smtp"]["starttls"]
        for account, secret in (("one", "MAIL_1"), ("two", "MAIL_2")):
            (key,) = (k for k, v in environment.items() if v == f"value-of-{secret}")
            for protocol in ("imap", "smtp"):
                command = accounts[account][protocol]["sasl"]["plain"]["password"]["command"]
                if sys.platform == "win32":
                    assert command[0] == str(tmp_path / "python.exe")
                assert command[-2:] == [key, account]
        process.exit(0)
        await eventually(lambda: not config.exists())
        assert mailbox_cleanup_threads and threading.get_ident() not in mailbox_cleanup_threads
        context = dataclasses.replace(context, project_id="project-a")
        assert not (await shell.call(request))["ok"]
        context = dataclasses.replace(context, project_id=None)
        channels.clear()
        assert not (await shell.call(request))["ok"]
        assert len(shell.launcher.processes) == 2


@pytest.mark.asyncio
async def test_himalaya_rechecks_access_at_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mailbox_cleanup_threads: list[int]
) -> None:
    monkeypatch.setattr(
        shell_module.himalaya_binary, "require_binary", lambda: tmp_path / "himalaya"
    )
    channels = [
        ChannelConfig(
            "work",
            "email",
            "agent-a",
            token_env_var="WORK",
            email=EmailSettings("a@example.org", "example.org", "example.org", mailbox_access=True),
        )
    ]

    def revoke(_key: str) -> str:
        channels.clear()
        return "mail-credential"

    async with started_shell(
        tmp_path,
        mailboxes=lambda agent_id: mailbox_channels(channels, agent_id),
        credential_resolver=revoke,
    ) as shell:
        context = dataclasses.replace(
            shell.context(), project_id=None, skill_env_keys=(CONFIG_KEY,)
        )
        monkeypatch.setattr(shell, "context", lambda: context)
        denied = await shell.call({"command": "himalaya", "env_keys": [CONFIG_KEY]})
        assert denied["error"]["code"] == "command_not_started"
        assert not channels and not shell.launcher.processes
        assert mailbox_cleanup_threads and threading.get_ident() not in mailbox_cleanup_threads


@pytest.mark.asyncio
async def test_ssh_command_uses_only_the_bound_host_and_remote_directory(
    shell: Shell,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace

    target = SshDirectory("devbox", "/srv/remote")
    context = replace(shell.context(), ssh_directory=target)
    monkeypatch.setattr(shell, "context", lambda: context)
    monkeypatch.setenv("SERVER_ONLY", "do-not-export")
    windows = replace(context, ssh_directory=SshDirectory("devbox", "C:/remote", "windows"))
    for remote in (context, windows):
        for malformed in (
            {"command": "build", "workdir": "project:local"},
            {"command": "build", "detached": True},
            {"command": "build", "workdir": "ssh://other/directory"},
            {"command": "echo 'a\0b'"},
        ):
            invalid = await dispatch_as_executor(
                shell.registry, remote, malformed, [SHELL_TOOL_NAME]
            )
            assert invalid["error"]["code"] == "invalid_arguments"
            assert invalid["error"]["message"].startswith(
                f"{remote.model_tool_name()} was not run:"
            )
    for workdir in ("subdir.", "subdir ", "subdir./child"):
        invalid = await dispatch_as_executor(
            shell.registry, windows, {"command": "build", "workdir": workdir}, [SHELL_TOOL_NAME]
        )
        assert invalid["error"]["code"] == "invalid_arguments"
    command = ["printf", "%s", "remote result!"]
    result = await shell.call(
        {"command": command, "workdir": " subdir ", "run_in_background": True}, tools=()
    )
    assert result["ok"], result
    assert "background_tasks" not in result["data"]["next"]
    assert shell.launcher.argv == [
        target.shell_argv("printf %s 'remote result!'", cwd="/srv/remote/ subdir ")
    ]
    assert shell.launcher.cwds == [ssh_client_cwd()]
    assert "SERVER_ONLY" not in shell.launcher.envs[0]
    assert shell.launcher.warm == [False]
    process = shell.launcher.processes[0]
    process.write("first line\nsecond line\nthird line\n")
    process.exit(255)
    await shell.manager.wait(result["data"]["command_id"], seconds=None)
    report = shell.manager.report(result["data"]["command_id"])
    assert report.ssh_host == "devbox"
    assert report.log_path and model_path(report.log_path) not in str(result)
    delivery = format_command_delivery(report, permissions=context.permissions)
    assert "background_tasks" not in delivery and model_path(report.log_path) not in delivery
    with_paging = format_command_delivery(
        report, names={BACKGROUND_TASKS_TOOL_NAME}.__contains__, permissions=context.permissions
    )
    assert BACKGROUND_TASKS_TOOL_NAME in with_paging
    register_background_tasks_tool(shell.registry, shell.manager)
    args = {"action": "status", "id": report.command_id, "offset": 1, "limit": 1}
    background = dataclasses.replace(context, tool_name=BACKGROUND_TASKS_TOOL_NAME)
    denied = await dispatch_as_executor(
        shell.registry, background, args, [BACKGROUND_TASKS_TOOL_NAME]
    )
    assert denied["error"]["code"] == "task_not_found"
    assert "first line" not in str(denied)
    allowed = [BACKGROUND_TASKS_TOOL_NAME, SHELL_TOOL_NAME]
    first = data(await dispatch_as_executor(shell.registry, background, args, allowed))
    assert "1| first line" in first["content"]
    args["offset"] = first["next_offset"]
    second = data(await dispatch_as_executor(shell.registry, background, args, allowed))
    assert "2| second line" in second["content"]
    listing = data(
        await dispatch_as_executor(shell.registry, background, {"action": "list"}, allowed)
    )
    assert "background_tasks" in listing["tasks"][0]["log"]
    assert model_path(report.log_path) not in str(listing)
    for other in (
        dataclasses.replace(background, ssh_directory=SshDirectory("other", "/srv/remote")),
        dataclasses.replace(background, session_id="unrelated"),
        dataclasses.replace(background, permissions=restricted(shell.commands.cwd)),
    ):
        denied = await dispatch_as_executor(shell.registry, other, args, allowed)
        assert denied["error"]["code"] == (
            "permission_denied" if other.permissions.restricted else "task_not_found"
        )
        assert "second line" not in str(denied)
    # A missing spool prevents paging while ordinary status can still show
    # the transcript captured in memory.
    report.log_path.unlink()
    unavailable_page = await dispatch_as_executor(shell.registry, background, args, allowed)
    assert unavailable_page["error"]["code"] == "output_unavailable"
    assert report.command_id in unavailable_page["error"]["message"]
    status = data(
        await dispatch_as_executor(
            shell.registry, background, {"action": "status", "id": report.command_id}, allowed
        )
    )
    assert "third line" in status["output"]
    from core.utils.ssh_authority import ssh_work_scope

    with ssh_work_scope(False):
        blocked = await shell.call({"command": "must not start"})
        unavailable = await shell.call({"command": "must not start", "workdir": "~/src"})
    assert unavailable["error"]["code"] == blocked["error"]["code"] == "command_not_started"
    assert unavailable["error"]["message"].startswith(f"{target.shell_name} was not run:")
    raw_diagnosis = "host-local error details"

    def broken_sftp(_directory: SshDirectory) -> Any:
        raise OSError(raw_diagnosis)

    monkeypatch.setattr(SshDirectory, "sftp", broken_sftp)
    unresolved = await shell.call({"command": "build", "workdir": "~/src"})
    shell.launcher.error = PermissionError(errno.EACCES, raw_diagnosis)
    no_client = await shell.call({"command": "build"})
    for failure in (unresolved, no_client):
        assert failure["error"]["code"] == "command_not_started"
        assert failure["error"]["retryable"] is False
        assert target.host in failure["error"]["message"]
        assert raw_diagnosis not in failure["error"]["message"]
        assert str(ssh_client_cwd()) not in failure["error"]["message"]
    assert report.exit_code == 255
    assert len(shell.launcher.processes) == 1
    refused = await shell.call({"command": "ignored", "env_keys": ["API_TOKEN"]})
    assert not refused["ok"]
    assert len(shell.launcher.processes) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("target", "home", "argument", "expected", "stored"),
    [
        (SshDirectory("build", "/srv"), "/home/dev", r"~/a\b", r"/home/dev/a\b", r"/home/dev/a\b"),
        (
            SshDirectory("build", "C:/src", "windows"),
            "/D:/Users/dev",
            "~/new",
            "/D:/Users/dev/new",
            "D:/Users/dev/new",
        ),
    ],
    ids=["posix-literal-backslash", "windows-drive"],
)
async def test_ssh_home_workdir_survives_review_launch_and_checkpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    target: SshDirectory,
    home: str,
    argument: str,
    expected: str,
    stored: str,
) -> None:
    homes = []

    def realpath(path: str) -> str:
        homes.append(path)
        return home

    monkeypatch.setattr(
        SshDirectory,
        "sftp",
        lambda _self: contextlib.nullcontext(SimpleNamespace(realpath=realpath)),
    )
    reviewed = []

    async def review(_context: ToolContext, _arguments: JsonObject, **prepared: Any) -> bool:
        reviewed.append(prepared["cwd"].as_posix())
        return True

    data_dir = tmp_path / "sessions"
    write_bootstrap_marker(data_dir)
    with contextlib.closing(ChatSessionManager(data_dir)) as sessions:
        sessions.create(OWNER.agent_id, OWNER.session_id, OWNER.project_id)
        async with command_harness(tmp_path, checkpoint_store=sessions) as commands:
            harness = Shell(commands, review_shell=review)
            worked: list[Any] = []
            context = dataclasses.replace(
                harness.context(),
                ssh_directory=target,
                worked_paths_hook=lambda _call, paths: worked.extend(paths),
            )
            args = {"command": "build", "workdir": argument, "run_in_background": True}

            checks = 0

            async def unavailable(_force: bool) -> Any:
                nonlocal checks
                checks += 1
                if checks == 1:  # Dispatch succeeded, the later worker admission cannot recheck.
                    return context.permissions, context.execution
                raise OSError("permission source unavailable")

            blocked = dataclasses.replace(context, approval_refresh_hook=unavailable)
            failed = await dispatch_as_executor(harness.registry, blocked, args, [SHELL_TOOL_NAME])
            assert failed["error"]["code"] == "command_not_started"
            assert failed["error"]["retryable"]
            assert not homes and not harness.launcher.processes
            result = await dispatch_as_executor(harness.registry, context, args, [SHELL_TOOL_NAME])
            command_id = data(result)["command_id"]
            context._commit_worked_paths()
            assert worked == [(target.host, expected)] and reviewed == [expected]
            assert homes == ["."]
            assert sessions.background_command_read()[0]["checkpoint"]["workdir"] == stored
            request = harness.launcher.requests[0]
            if request is not None:
                lines = request.splitlines()
                assert base64.b64decode(lines[2]).decode() == stored
                harness.launcher.processes[0].exit(int(lines[1]) + 1)
            else:
                assert harness.launcher.argv[0] == target.shell_argv("build", cwd=expected)
                harness.launcher.processes[0].exit(0)
            await commands.finish(command_id)

        async with command_harness(tmp_path, checkpoint_store=sessions) as restored:
            await restored.manager.wait_recovered()
            report = restored.manager.report(command_id)
            assert report.workdir.as_posix() == stored
            if target.platform == "windows":
                problem = shell_results.not_run_problem(report)
                assert problem and f"enter {stored} on {target.host}" in problem[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["target-changed", "access-revoked", "refresh-failed"])
async def test_ssh_command_submitted_before_access_changed_withholds_output(
    shell: Shell, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failure: str
) -> None:
    target = SshDirectory("devbox", "/srv/remote")
    execution = {"computer_id": target.computer_id, "allowed_computer_ids": [target.computer_id]}
    changed = False
    refreshes: list[bool] = []
    caplog.set_level(logging.DEBUG, logger="vbot.tools.shell")

    async def refresh(force: bool) -> tuple[PermissionBoundary, JsonObject]:
        refreshes.append(force)
        if changed and failure == "refresh-failed":
            raise OSError("private refresh detail")
        if changed and failure == "target-changed":
            return PermissionBoundary.UNRESTRICTED, {**execution, "computer_id": "another"}
        return (
            restricted(shell.commands.cwd) if changed else PermissionBoundary.UNRESTRICTED
        ), execution

    context = dataclasses.replace(
        shell.context(), ssh_directory=target, execution=execution, approval_refresh_hook=refresh
    )
    monkeypatch.setattr(shell, "context", lambda: context)
    call = shell.call({"command": "build"})
    process = await shell.started()
    for line in ("first", "second", "third"):
        count = len(refreshes)
        process.write(f"{line}\n")
        await shell.commands.advance(0.5)
        await eventually(lambda line=line: line in str(shell.live_output))
        assert refreshes[count:] == [False]
    changed = True
    count = len(refreshes)
    process.write("private result\n")
    await shell.commands.advance(0.5)
    await eventually(lambda: len(refreshes) > count)
    assert "private result" not in str(shell.live_output)
    process.exit(0)
    result = await shell.returned(call)
    assert result["error"]["code"] == "command_output_withheld"
    assert result["error"]["retryable"] is False
    assert "private result" not in str(result) and "private result" not in str(shell.live_output)
    assert len(shell.launcher.processes) == 1
    diagnostics = [
        record
        for record in caplog.records
        if record.name == "vbot.tools.shell" and "Withheld SSH command output" in record.msg
    ]
    phases = []
    for record in diagnostics:
        assert isinstance(record.args, tuple)
        phases.append(record.args[1])
    assert phases == ["live", "final"]
    assert [record.levelno for record in diagnostics] == [
        logging.WARNING if failure == "refresh-failed" else logging.DEBUG,
        logging.DEBUG,
    ]
    assert "private refresh detail" not in caplog.text and "private result" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("confined", [False, True])
async def test_agent_secrets_reach_only_the_command_environment(
    tmp_path: Path, confined: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SecretStore(
        data_directory(tmp_path, "secrets-data"),
        protections=(KeyFileProtection(directories=(tmp_path / "keys",)),),
    )
    secrets = AgentSecrets(store, clock=lambda: datetime.now(UTC))
    secret = secrets.create(
        name="github",
        kind="login",
        values={"username": "julian", "password": "hunter2-very-secret"},
        actor="user",
        agents=["agent-a@project-a"],
        lifetime="once",
        session_id="session-a",
    )
    analyzer = FakeAnalyzer(plan("login"))
    permissions = restricted(tmp_path) if confined else PermissionBoundary.UNRESTRICTED
    scratch = ScratchAreas(
        tmp_path,
        identity=lambda _addr: "generation",
        ancestors=lambda _addr: (),
        busy_sessions=lambda: (),
    )
    reviewed: list[dict[str, str]] = []

    async def review(context: ToolContext, _arguments: JsonObject, **_prepared: Any) -> bool:
        # The reviewer cannot clear the source bindings later shown by the approval card.
        clear = getattr(context.shell_credential_sources, "clear", None)
        if clear:
            clear()
        reviewed.append(dict(context.shell_credential_sources))
        assert secrets.recent_uses(secret.id) == []
        return True

    loop_thread = threading.get_ident()
    remember = secrets.remember_value

    def resolve_credential(name: str) -> str:
        assert threading.get_ident() != loop_thread
        return f"value-of-{name}"

    def remember_credential(value: str) -> None:
        assert threading.get_ident() != loop_thread
        remember(value)

    monkeypatch.setattr(secrets, "remember_value", remember_credential)
    async with started_shell(
        tmp_path,
        secrets=secrets,
        credential_resolver=resolve_credential,
        analyzer=analyzer,
        permissions=permissions,
        review_shell=review,
        scratch_areas=scratch,
    ) as shell:
        refused = await shell.call({"command": "login {{secret:GITHUB.password}}"})
        shadowed = await shell.call(
            {"command": "login", "env": {"TMPDIR": "{{secret:GITHUB.password}}"}}
        )
        assert shadowed["error"]["code"] == "invalid_arguments"
        conflicts = [("API_TOKEN", "API_TOKEN"), ("GITHUB_USERNAME", "GITHUB")]
        if sys.platform == "win32":
            conflicts.append(("api_token", "API_TOKEN"))
        for name, source in conflicts:
            conflict = await shell.call(
                {
                    "command": "login",
                    "env_keys": [source],
                    "env": {name: "{{secret:GITHUB.password}}"},
                }
            )
            assert conflict["error"]["code"] == "invalid_arguments"
        assert secrets.recent_uses(secret.id) == [] and shell.launcher.processes == []
        if confined:
            startup = secrets.create(
                name="BASH_ENV",
                kind="token",
                values={"value": "setup.sh"},
                actor="user",
                agents=["agent-a@project-a"],
            )
            for env in (
                {"BASH_ENV": "setup.sh"},
                {"BASH_ENV": "{{secret:GITHUB.password}}"},
                {"Path": "{{secret:GITHUB.password}}"},
                {"GIT_CONFIG_SYSTEM": "alternate.conf"},
                *(
                    [{"PathExt": ".EXE"}, {"ComSpec": "{{secret:GITHUB.password}}"}]
                    if sys.platform == "win32"
                    else []
                ),
            ):
                blocked = await shell.call({"command": "echo ok", "env": env})
                assert blocked["error"]["code"] == "invalid_arguments"
            blocked = await shell.call({"command": "echo ok", "env_keys": [startup.name]})
            assert blocked["error"]["code"] == "invalid_arguments"
            assert secrets.recent_uses(startup.id) == []
            assert secrets.get(secret.id) == secret
            assert secrets.recent_uses(secret.id) == []
            assert shell.launcher.processes == []
        call = shell.call(
            {
                # An escaped reference runs as the reference text itself.
                "command": "login {{!secret:GITHUB}}",
                "env_keys": ["GITHUB", "API_TOKEN"],
                "env": {
                    "PGPASSWORD": "{{secret:GITHUB.password}}",
                    "GITHUB_PASSWORD": "{{secret:GITHUB}}",
                    "DOC": "{{!secret:A}} b",
                },
            }
        )
        process = await shell.started()
        assert secrets.get(secret.id) is None
        discovered = "ghp_" + "aB3dE5fG7hJ9kL2mN4pQ6rS8tU0vW1xY3zA5"
        # Live output is masked; a value still being written is held back.
        process.write(f"found {discovered}\ngot hunter2-very-secret\nnext hunter2-ve")
        await eventually(lambda: shell.live_output)
        process.exit(0)
        await shell.returned(call)

    if confined:
        assert analyzer.lines
        for command, _, _, checked_env in analyzer.lines:
            assert command == "login {{secret:GITHUB}}"
            assert (
                not {"GITHUB_USERNAME", "GITHUB_PASSWORD", "PGPASSWORD", "API_TOKEN"}
                & checked_env.keys()
            )
            assert checked_env["DOC"] == "{{secret:A}} b"

    assert shell.live_output[-1]["output"] == (
        "found {{secret:GITHUB_TOKEN}}\ngot [redacted]\nnext "
    )
    environment = secrets.environment(OWNER, "GITHUB_TOKEN")
    assert environment is not None and environment[0]["GITHUB_TOKEN"] == discovered
    assert refused["ok"] is False
    assert len(shell.launcher.processes) == 1
    command, env = launched(shell.launcher)
    assert command == "login {{secret:GITHUB}}"
    assert (env["GITHUB_USERNAME"], env["GITHUB_PASSWORD"], env["PGPASSWORD"]) == (
        "julian",
        "hunter2-very-secret",
        "hunter2-very-secret",
    )
    assert env["DOC"] == "{{secret:A}} b"
    assert reviewed == [
        {
            "API_TOKEN": "API_TOKEN",
            "GITHUB_USERNAME": "{{secret:GITHUB.username}}",
            "GITHUB_PASSWORD": "{{secret:GITHUB}}",
            "PGPASSWORD": "{{secret:GITHUB.password}}",
        }
    ]
    # A credential a command received is masked from then on, like a Secret.
    assert secrets.masker.mask("value-of-API_TOKEN") == "[redacted]"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", ["permissions", "workdir", "shell", "launch", "unicode", "nul", "detached_closed"]
)
async def test_one_time_secrets_are_spent_only_after_shell_preparation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    store = SecretStore(
        data_directory(tmp_path, "secrets-data"),
        protections=(KeyFileProtection(directories=(tmp_path / "keys",)),),
    )
    secrets = AgentSecrets(store, clock=lambda: datetime(2026, 11, 9, tzinfo=UTC))
    secret = secrets.create(
        name="ONE_TIME",
        kind="token",
        values={"value": "one-time-test-value"},
        actor="user",
        agents=["agent-a@project-a"],
        lifetime="once",
        session_id="session-a",
    )
    directory = tmp_path / "work"
    directory.mkdir()
    resolved = False
    environment = secrets.environment

    def resolve(*args: Any, **kwargs: Any) -> Any:
        nonlocal resolved
        result = environment(*args, **kwargs)
        resolved = True
        if failure == "workdir":
            directory.rmdir()
        if failure == "unicode":
            assert result is not None
            result[0]["ONE_TIME"] = "bad\ud800value"
        return result

    monkeypatch.setattr(secrets, "environment", resolve)
    if failure == "permissions":
        revalidate = ToolContext.revalidate_permissions

        async def changed(context: ToolContext, **kwargs: Any) -> None:
            await revalidate(context, **kwargs)
            if resolved:
                object.__setattr__(context, "permissions", restricted(tmp_path))

        monkeypatch.setattr(ToolContext, "revalidate_permissions", changed)
    elif failure == "shell":

        def missing(*args: Any, **kwargs: Any) -> Any:
            raise shell_module.HostShellMissingError("test shell unavailable")

        monkeypatch.setattr(shell_module, "host_shell_start", missing)
    async with started_shell(
        tmp_path, secrets=secrets, credential_resolver=lambda _name: "prefix\0suffix"
    ) as shell:
        if failure == "launch":
            shell.launcher.error = OSError(errno.EAGAIN, "test launch unavailable")
        if failure == "detached_closed":
            await shell.manager.shutdown()
        keys = ["ONE_TIME", "API_TOKEN"] if failure == "nul" else ["ONE_TIME"]
        result = await shell.call(
            {
                "command": "login",
                "env_keys": keys,
                "workdir": str(directory),
                "detached": failure == "detached_closed",
            }
        )
        assert resolved
        assert not shell.launcher.processes
        assert result["error"]["code"] == (
            "invalid_arguments"
            if failure in ("permissions", "workdir", "unicode", "nul")
            else "command_not_started"
        )
        if failure == "launch":
            assert secrets.get(secret.id) is None
            assert result["error"]["retryable"] is False
            assert "ONE_TIME" not in result["error"]["message"]
            assert "provide them again before retrying" in result["error"]["message"]
        else:
            assert secrets.get(secret.id) == secret
        assert "one-time-test-value" not in str(result)
        if failure == "nul":
            assert "prefix" not in str(result) and "suffix" not in str(result)


@windows_only
@pytest.mark.asyncio
@pytest.mark.parametrize("background", [False, True])
async def test_bootstrap_refusal_reports_spent_one_time_secrets(
    tmp_path: Path, background: bool
) -> None:
    store = SecretStore(
        data_directory(tmp_path, "secrets-data"),
        protections=(KeyFileProtection(directories=(tmp_path / "keys",)),),
    )
    secrets = AgentSecrets(store, clock=lambda: datetime(2026, 11, 9, tzinfo=UTC))
    secret = secrets.create(
        name="ONE_TIME",
        kind="token",
        values={"value": "one-time-test-value"},
        actor="user",
        agents=["agent-a@project-a"],
        lifetime="once",
        session_id="session-a",
    )
    async with started_shell(tmp_path, secrets=secrets) as shell:
        call = shell.call(
            {"command": "login", "env_keys": ["ONE_TIME"], "run_in_background": background}
        )
        process = await shell.started()
        assert secrets.get(secret.id) is None
        command_id = data(await call)["command_id"] if background else None
        process.exit(not_run_code(shell.launcher, "request_unreadable"))
        if command_id is None:
            failure = (await shell.returned(call))["error"]
            assert (failure["code"], failure["retryable"]) == ("command_not_started", False)
            texts = [failure["message"]]
        else:
            report = await shell.commands.finish(command_id)
            assert report.consumed_once_secrets
            register_background_tasks_tool(shell.registry, shell.manager)
            status = data(
                await dispatch_as_executor(
                    shell.registry,
                    dataclasses.replace(shell.context(), tool_name=BACKGROUND_TASKS_TOOL_NAME),
                    {"action": "status", "id": command_id},
                    [SHELL_TOOL_NAME, *COMPANIONS],
                )
            )
            assert status["status"] == "not_run"
            texts = [status["not_run_because"], shell.sink.bodies[0]]
        for text in texts:
            assert "ONE_TIME" not in text and "provide them again before retrying" in text
            assert shell_results.RUN_AGAIN not in text
            assert "one-time-test-value" not in text


@pytest.mark.asyncio
async def test_an_empty_env_value_reaches_the_command(shell: Shell) -> None:
    call = shell.call({"command": "build", "env": {"EMPTY": "", "MODE": "ci"}})
    (await shell.started()).exit(0)
    await shell.returned(call)

    command, env = launched(shell.launcher)
    assert (command, env["EMPTY"], env["MODE"]) == ("build", "", "ci")
    if sys.platform == "win32":
        # PowerShell on .NET 8 removes a variable it sets to an empty value, so the
        # call starts a shell of its own that starts with the value.
        assert shell.launcher.envs[0]["EMPTY"] == "" and shell.launcher.warm == [False]


@pytest.mark.parametrize("terminal", [True, False])
@pytest.mark.asyncio
async def test_leniently_read_arguments_run_with_a_note(shell: Shell, terminal: bool) -> None:
    tools = COMPANIONS if terminal else (BACKGROUND_TASKS_TOOL_NAME,)
    call = shell.call(
        {
            "cmd": "ls",
            "timeout": 60000,
            "env_keys": ["PATH"],
            "is_background": "0",
            "pty": True,
            "stdin": "y",
        },
        tools=tools,
    )
    (await shell.started()).exit(0)

    result = data(await shell.returned(call))
    assert result["status"] == "exited"
    notes = result["notes"]
    assert "60 s" in notes[0] and "600" in notes[0]
    # A terminal or input cannot be had; the note names terminal only when it can be called.
    assert notes[1].startswith("pty has no effect: commands run without a terminal")
    assert notes[1].endswith(" with terminal.") is terminal
    assert notes[2].startswith("stdin has no effect: commands get no input.")
    assert notes[3] == (
        "PATH is not a granted credential, so the command sees the value it inherits; "
        "env_keys is only for granted credentials."
    )
    assert len(notes) == 4


@pytest.mark.asyncio
async def test_each_shell_start_resolves_its_fresh_environment_off_loop(
    shell: Shell, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop_thread = threading.get_ident()
    prepared: list[tuple[int, str]] = []
    resolved: list[tuple[int, str | None]] = []
    current_path = "first-path"
    tmp_path = shell.commands.cwd

    def environment(*_args: Any, **_kwargs: Any) -> CommandEnvironment:
        prepared.append((threading.get_ident(), current_path))
        return CommandEnvironment({"PATH": current_path}, {})

    def executable(name: str, *, path: str | None = None) -> str:
        if path is None:
            path = str(Path(name).parent)
        resolved.append((threading.get_ident(), path))
        return str(tmp_path / str(path) / "fixture-shell")

    monkeypatch.setattr(shell_module, "command_environment", environment)
    monkeypatch.setattr(_shell_launch.shutil, "which", executable)
    monkeypatch.setattr(
        _shell_launch, "powershell_executable", lambda path: Path(executable("pwsh", path=path))
    )
    for count, path in enumerate(("first-path", "changed-path"), start=1):
        current_path = path
        result = data(await shell.call({"command": "build", "run_in_background": True}))
        assert result["status"] == "running"
        assert shell.launcher.argv[-1][0] == str(tmp_path / path / "fixture-shell")
        assert shell.launcher.envs[-1]["PATH"] == path
        (await shell.started(count)).exit(0)

    assert [path for _thread, path in resolved] == [
        path if sys.platform == "win32" else str(tmp_path / path)
        for path in ("first-path", "changed-path")
    ]
    assert {path for _thread, path in prepared} == {"first-path", "changed-path"}
    assert all(thread != loop_thread for thread, _path in [*prepared, *resolved])


@pytest.mark.asyncio
async def test_calls_refused_before_the_start_run_nothing(
    shell: Shell, monkeypatch: pytest.MonkeyPatch
) -> None:
    tmp_path = shell.commands.cwd
    missing = await shell.call({"command": "ls", "workdir": "nope"})
    file = tmp_path / "notes.txt"
    file.touch()
    real_stat = os.stat
    checked = False

    def losing_access(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        nonlocal checked
        if isinstance(path, (str, os.PathLike)) and Path(path) == file:
            if checked:
                raise PermissionError(errno.EACCES, "Access denied", str(file))
            checked = True
        return real_stat(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", losing_access)
        a_file = await shell.call({"command": "ls", "workdir": "notes.txt"})
    secret = await shell.call({"command": "ls", "env_keys": ["UNKNOWN_SECRET_FOR_TEST"]})
    # No environment variable can hold a NUL character.
    nul = await shell.call({"command": "ls", "env": {"DATA": "a\x00b"}})
    for malformed in (
        {"command": "ls", "is_background": 0.5},
        {"command": "ls", "detached": "maybe"},
        {"command": "ls", "detached": True, "run_in_background": True},
        {"command": "ls", "detached": True, "mode": "foreground"},
        {"command": "ls", "detached": True, "notify_on_complete": True},
        {"detached": True, "action": {"command": "ls", "mode": "foreground"}},
        {"detached": True, "action": {"command": "ls", "notifyOnComplete": True}},
        {"command": "ls", "mode": "background", "detached": True},
        {"command": "echo '\ud800'"},
        {"command": ["program", "a\0b", "last"]},
        {"command": "ls", "env": {"DATA": "\udfff", "EMPTY": ""}},
        {"command": "ls", "env": {"\ud800": "value"}},
    ):
        assert (await shell.call(malformed))["error"]["code"] == "invalid_arguments"
    inspect = await shell.call({"action": {"type": "inspect", "command": "ls"}})
    wrappers = (
        (["pwsh", "-Command"], ["PWSH.exe", "-NoProfile", "-C"])
        if sys.platform == "win32"
        else (["bash", "-c"], ["bash", "-lc"], ["bash", "--login", "-c"])
    )
    for argv in wrappers:
        missing_script = await shell.call({"command": argv})
        assert missing_script["error"]["code"] == "invalid_arguments"
    for env in (
        {"UNKNOWN_FOR_SHELL_TEST": "$UNKNOWN_FOR_SHELL_TEST"},
        {"PATH": "$PATH:extra"},
        {"SIGNING_KEYS": "123456"},
        {"API_TOKENS": 654321},
    ):
        invalid_env = await shell.call({"command": "ls", "env": env})
        assert invalid_env["error"]["code"] == "invalid_arguments"
    granted_name = "login_handle" if sys.platform == "win32" else "LOGIN_HANDLE"
    granted_literal = await dispatch_as_executor(
        shell.registry,
        dataclasses.replace(shell.context(), skill_env_keys=("LOGIN_HANDLE",)),
        {"command": "ls", "env": {granted_name: "private-test-value"}},
        [SHELL_TOOL_NAME],
    )
    assert granted_literal["error"]["code"] == "invalid_arguments"
    assert "private-test-value" not in granted_literal["error"]["message"]
    gone = tmp_path / "gone"
    missing_cwd = await dispatch_as_executor(
        shell.registry,
        dataclasses.replace(shell.context(), cwd=gone),
        {"command": "ls"},
        [SHELL_TOOL_NAME],
    )

    # The working directory's path, so a path relative to it can be passed.
    assert missing["error"]["message"] == (
        f"{SHELL_MODEL_NAME} was not run: workdir {model_path(tmp_path / 'nope')} is not "
        "an existing directory. Pass an existing directory, or omit workdir to use the working "
        f"directory {model_path(tmp_path)}."
    )
    assert a_file["error"]["message"] == (
        f"{SHELL_MODEL_NAME} was not run: workdir {model_path(tmp_path / 'notes.txt')} is "
        "a file, not a directory. Pass the directory it is in, or omit workdir to use the "
        f"working directory {model_path(tmp_path)}."
    )
    # Omitting workdir cannot help when the working directory itself is missing.
    assert missing_cwd["error"]["message"] == (
        f"{SHELL_MODEL_NAME} was not run: the working directory {model_path(gone)} is not an "
        "existing directory. Pass an existing directory as workdir."
    )
    assert "not granted to this Agent" in secret["error"]["message"]
    assert nul["error"]["code"] == "invalid_arguments"
    assert inspect["error"]["code"] == "invalid_arguments"
    conflict = await shell.call({"command": "ls", "timeout": 5, "timeout_ms": 5})
    assert conflict["error"]["code"] == "invalid_arguments"
    conflict = await shell.call({"command": "ls", "timeout": 20, "timeout_seconds": 20000})
    assert conflict["error"]["code"] == "invalid_arguments"
    conflict = await shell.call({"command": "ls", "timeout": "10000s", "timeout_seconds": 10})
    assert conflict["error"]["code"] == "invalid_arguments"
    for arguments in (
        {"commands": ["python", "-c", "print(1)"]},
        {"commands": ["npm install", "npm test"]},
        {"command": "pytest", "request": {"commands": ["pytest", "ruff"]}},
    ):
        refused = await shell.call(arguments)
        assert refused["error"]["code"] == "invalid_arguments"
        assert "command line" in refused["error"]["message"]
    empty_conflict = await shell.call({"command": "echo ok", "commands": []})
    assert empty_conflict["error"]["code"] == "invalid_arguments"
    for malformed_notes in (True, [["stdin", "input"]]):
        invalid_notes = await shell.call(
            {
                "command": "ls",
                "no_effect_fields": malformed_notes,
                "tty": True,
                "run_in_background": True,
            }
        )
        assert invalid_notes["error"]["code"] == "invalid_arguments"
        assert "no_effect_fields" in invalid_notes["error"]["message"]
    assert shell.launcher.argv == []


@pytest.mark.parametrize(
    ("error", "retryable", "fragment", "checking_workdir"),
    [
        (
            PermissionError(errno.EACCES, "Zugriff verweigert"),
            False,
            "pass that directory as workdir",
            False,
        ),
        (
            OSError(errno.ENOMEM, "Nicht genug Speicher"),
            True,
            "out of memory or process resources",
            False,
        ),
        (
            OSError(errno.ENOSPC, "Datenträger voll"),
            False,
            "Tell the user that the disk is full.",
            False,
        ),
        (OSError(errno.EIO, "E/A-Fehler"), True, f"(operating system error {errno.EIO})", False),
        # The directory was removed after the call was checked.
        (
            FileNotFoundError(errno.ENOENT, "Pfad nicht gefunden"),
            False,
            "is not an existing",
            False,
        ),
        (
            PermissionError(errno.EACCES, "Zugriff verweigert"),
            False,
            "pass that directory as workdir",
            True,
        ),
        (OSError(errno.EIO, "E/A-Fehler"), True, f"(operating system error {errno.EIO})", True),
    ],
    ids=[
        "access-denied",
        "out-of-resources",
        "disk-full",
        "other",
        "workdir-removed",
        "workdir-unreadable",
        "workdir-io-failure",
    ],
)
@pytest.mark.asyncio
async def test_a_shell_that_cannot_start_names_the_state_instead_of_the_raw_error(
    shell: Shell,
    error: OSError,
    retryable: bool,
    fragment: str,
    checking_workdir: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workdir = shell.commands.cwd / "build"
    workdir.mkdir()
    if checking_workdir:
        stat = os.stat

        def unavailable(path: Any, *args: Any, **kwargs: Any) -> Any:
            if isinstance(path, (str, os.PathLike)) and Path(path) == workdir:
                raise error
            return stat(path, *args, **kwargs)

        monkeypatch.setattr(os, "stat", unavailable)
        call = shell.call({"command": "make", "workdir": "build"})
    else:
        shell.launcher.gate = asyncio.Event()
        call = shell.call({"command": "make", "workdir": "build"})
        await eventually(lambda: bool(shell.launcher.argv), attempts=2000)
        if isinstance(error, FileNotFoundError):
            workdir.rmdir()
        shell.launcher.error = error
        shell.launcher.gate.set()

    failure = (await call)["error"]
    message = failure["message"]
    assert (failure["code"], failure["retryable"]) == ("command_not_started", retryable)
    assert message.startswith(f"{SHELL_MODEL_NAME} was not run: ")
    assert fragment in message
    # The host's own message names neither the state nor the next step.
    assert str(error.strerror) not in message
    if isinstance(error, PermissionError):
        assert model_path(workdir) in message
    if checking_workdir:
        assert shell.launcher.argv == []
    # Out of resources, the Agent can free some by stopping its background commands.
    assert stop_calls(message) == ([{"action": "list"}] if error.errno == errno.ENOMEM else [])


@pytest.mark.asyncio
async def test_a_closed_session_is_identified_when_its_command_cannot_start(tmp_path: Path) -> None:
    data_dir = tmp_path / "sessions"
    write_bootstrap_marker(data_dir)
    with contextlib.closing(ChatSessionManager(data_dir)) as sessions:
        async with command_harness(tmp_path, checkpoint_store=sessions) as commands:
            shell = Shell(commands)
            for detached in (False, True):
                failure = (await shell.call({"command": "build", "detached": detached}))["error"]
                assert (failure["code"], failure["retryable"]) == ("command_not_started", False)
                assert "Session" in failure["message"]
            assert shell.launcher.argv == []


@windows_only
@pytest.mark.parametrize(
    ("reason", "removed", "retryable", "fragment"),
    [
        ("request_unreadable", False, True, "could not pass the command to the shell"),
        ("workdir_unavailable", False, False, "pass that directory as workdir"),
        # The directory was removed after the call was checked.
        ("workdir_unavailable", True, False, "is no longer an existing directory"),
        ("language_mode_unavailable", False, False, "PowerShell's language mode prevents"),
        ("guards_unavailable", False, False, "could not load its PowerShell command guards"),
    ],
    ids=["request-unreadable", "workdir-unavailable", "workdir-removed", "language-mode", "guards"],
)
@pytest.mark.asyncio
async def test_a_shell_that_ran_nothing_fails_the_call(
    shell: Shell, reason: NotRunReason, removed: bool, retryable: bool, fragment: str
) -> None:
    # PowerShell's bootstrap exits with the request's own code and prints nothing.
    workdir = shell.commands.cwd / "build"
    workdir.mkdir()
    call = shell.call({"command": "make", "workdir": "build"})
    process = await shell.started()
    if removed:
        workdir.rmdir()
    exit_code = not_run_code(shell.launcher, reason)
    process.exit(exit_code)

    failure = (await shell.returned(call))["error"]
    message = failure["message"]
    assert (failure["code"], failure["retryable"]) == ("command_not_started", retryable)
    assert message.startswith(f"{SHELL_MODEL_NAME} was not run: ")
    assert fragment in message
    assert str(exit_code) not in message
    if reason == "workdir_unavailable":
        assert model_path(workdir) in message


@pytest.mark.parametrize("companion", [True, False])
@pytest.mark.asyncio
async def test_command_over_the_running_command_limit_says_how_to_make_room(
    shell: Shell, companion: bool
) -> None:
    # The harness's manager runs at most three commands.
    for _ in range(3):
        assert data(await shell.call({"command": "serve", "run_in_background": True}))
    tools = COMPANIONS if companion else ("terminal",)

    refused = await shell.call({"command": "ls"}, tools=tools)

    assert (refused["error"]["code"], refused["error"]["retryable"]) == ("command_limit", True)
    message = refused["error"]["message"]
    assert message.startswith(
        f"{SHELL_MODEL_NAME} was not run: vBot already runs 3 commands, the most it runs at once."
    )
    assert stop_calls(message) == ([{"action": "list"}] if companion else [])
    assert len(shell.launcher.argv) == 3


@pytest.mark.asyncio
async def test_workdir_runs_in_the_named_directory_or_project(tmp_path: Path) -> None:
    directory = tmp_path / "repository"
    directory.mkdir()
    literal = tmp_path / " repository"
    literal.mkdir()
    gone = tmp_path / "gone"
    async with started_shell(
        tmp_path, projects=FakeProjects({"vbot": directory, "moved": gone})
    ) as shell:
        for count, workdir in enumerate(("project:vbot", literal.name), start=1):
            call = shell.call({"command": "ls", "workdir": workdir})
            (await shell.started(count)).exit(0)
            assert data(await shell.returned(call))["status"] == "exited"
        unknown = await shell.call({"command": "ls", "workdir": "project:other"})
        missing = await shell.call({"command": "ls", "workdir": "project:moved"})
        if sys.platform == "win32":
            for name in ("repository.", "repository "):
                refused = await shell.call({"command": "ls", "workdir": name})
                assert refused["error"]["code"] == "invalid_arguments"

    assert shell.launcher.cwds == [directory.resolve(), literal.resolve()]
    assert unknown["error"]["code"] == "invalid_arguments"
    assert "project:other" in unknown["error"]["message"]
    assert missing["error"]["code"] == "invalid_arguments"
    assert "moved" in missing["error"]["message"]
    assert model_path(gone) in missing["error"]["message"]


@pytest.mark.asyncio
async def test_update_handoff_token_is_claimable_exactly_while_the_command_runs(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    handoffs = UpdateHandoffs(data_dir)
    async with started_shell(tmp_path, update_handoffs=handoffs) as shell:
        result = data(await shell.call({"command": "vbot update", "run_in_background": True}))
        assert result["status"] == "running"
        process = await shell.started()
        token = launched(shell.launcher)[1]["VBOT_UPDATE_HANDOFF"]

        ticket = handoffs.mint(token)
        assert read_update_handoff_ticket(data_dir, ticket.ticket_id).acknowledged is False
        for callback in shell.persisted:
            callback()
        assert read_update_handoff_ticket(data_dir, ticket.ticket_id).acknowledged

        def released(candidate: str) -> bool:
            try:
                handoffs.mint(candidate)
            except UpdateHandoffUnavailableError:
                return True
            return False

        # Processes the command left running keep the token claimable.
        process.exit(0, leftovers=[RunningProcess(42, "vbot.exe")])
        await shell.commands.advance(5)
        assert shell.manager.report(result["command_id"]).ended
        assert not released(token)
        process.end_leftovers()
        await shell.commands.finish(result["command_id"])
        await eventually(lambda: released(token))

        # A command that cannot start says so and releases its token at once.
        shell.launcher.error = OSError("spawn unavailable")
        failed = await shell.call({"command": "vbot update"})
        assert failed["error"]["code"] == "command_not_started"
        assert failed["error"]["retryable"] is True
        assert released(launched(shell.launcher, -1)[1]["VBOT_UPDATE_HANDOFF"])

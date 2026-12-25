"""Shell Tool arguments: other harnesses' shapes, rejections, timeouts and env."""

from __future__ import annotations

import pytest

import core.tools._shell_arguments as shell_arguments
from core.tools._shell_arguments import (
    normalize_shell_arguments,
    resolve_timeout,
    shell_display_parts,
    split_env_object,
)
from core.tools.model_names import SHELL_MODEL_NAME
from core.tools.shell import shell_detail_blocks

NOT_RUN = f"{SHELL_MODEL_NAME} was not run: "


# --- Argument shapes -------------------------------------------------------


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ({"cmd": "ls"}, {"command": "ls"}),
        ({"script": "ls", "cwd": "src"}, {"command": "ls", "workdir": "src"}),
        ({"command": "ls", "directory": "src"}, {"command": "ls", "workdir": "src"}),
        ({"command": "ls", "working_directory": "src"}, {"command": "ls", "workdir": "src"}),
        ({"commands": ["git status"]}, {"command": "git status"}),
        ({"command": "pytest\nruff"}, {"command": "pytest\nruff"}),
        ({"command": ["ls"]}, {"command": "ls"}),
        ({"command": "ls", "timeout_ms": 5000}, {"command": "ls", "timeout_ms": 5000}),
        ({"command": "ls", "timeout_secs": 5}, {"command": "ls", "timeout_seconds": 5}),
        ({"command": "ls", "mode": "auto"}, {"command": "ls", "run_in_background": False}),
        ({"command": "ls", "mode": "bg"}, {"command": "ls", "run_in_background": True}),
        ({"command": "ls", "mode": "detached"}, {"command": "ls", "run_in_background": True}),
        ({"command": "ls", "detach": "true"}, {"command": "ls", "detached": True}),
        ({"command": "ls", "mode": ""}, {"command": "ls"}),
        ({"command": "ls", "run_in_background": ""}, {"command": "ls"}),
        ({"command": "ls", "background": "true"}, {"command": "ls", "run_in_background": True}),
        ({"command": "ls", "background": 1.0}, {"command": "ls", "run_in_background": True}),
        ({"command": "ls", "is_background": "0"}, {"command": "ls", "run_in_background": False}),
        (
            {"command": "ls", "background": True, "mode": "background", "run_in_background": True},
            {"command": "ls", "run_in_background": True},
        ),
        (
            {"command": "ls", "background_after_seconds": 0},
            {"command": "ls", "run_in_background": True},
        ),
        # A terminal, input or a yield time cannot be had: the command runs with a note.
        (
            {"command": "ls", "yieldMs": 10000, "pty": True, "stdin": "y\n"},
            {
                "command": "ls",
                "no_effect_fields": {"yieldMs": "wait", "pty": "terminal", "stdin": "input"},
            },
        ),
        ({"command": "ls", "tty": False, "interactive": "false", "input": ""}, {"command": "ls"}),
        (
            {"command": "ls", "explanation": "List files"},
            {"command": "ls", "description": "List files"},
        ),
        (
            {"command": "ls", "description": "Mine", "justification": "Other"},
            {"command": "ls", "description": "Mine"},
        ),
        (
            {"command": "ls", "title": "Check working directory"},
            {"command": "ls", "description": "Check working directory"},
        ),
        ({"command": "ls", "label": "List"}, {"command": "ls", "description": "List"}),
        ({"command": "ls", "summary": "List"}, {"command": "ls", "description": "List"}),
        (
            {
                "command": "ls",
                "login": True,
                "max_output_tokens": 1000,
                "notifyOnComplete": True,
                "dangerouslyDisableSandbox": True,
                "sandbox_permissions": "use_default",
                "require_user_approval": False,
                "user": "",
            },
            {"command": "ls"},
        ),
        ({"command": "ls", "env_keys": []}, {"command": "ls"}),
        ({"command": "ls", "env_keys": ["none"]}, {"command": "ls"}),
        ({"command": "ls", "env_keys": [""]}, {"command": "ls"}),
        # Beside a real name a placeholder stays, and the call is refused.
        (
            {"command": "ls", "env_keys": ["TOKEN_A", "none"]},
            {"command": "ls", "env_keys": ["TOKEN_A", "none"]},
        ),
        ({"command": "ls", "timeout": None, "env_keys": None, "env": None}, {"command": "ls"}),
        ({"command": "ls", "timeout": "120s"}, {"command": "ls", "timeout_seconds": 120}),
        ({"command": "ls", "timeout": "2 min"}, {"command": "ls", "timeout_seconds": 120}),
        ({"command": "ls", "timeout": "500ms"}, {"command": "ls", "timeout_seconds": 0.5}),
        ({"command": "ls", "env_keys": "TOKEN_A"}, {"command": "ls", "env_keys": ["TOKEN_A"]}),
        (
            # OpenAI local_shell wraps the call in an action object.
            {
                "action": {
                    "type": "exec",
                    "command": ["ls"],
                    "working_directory": "src",
                    "timeout_ms": 5000,
                    "env": {"DEBUG": "1"},
                }
            },
            {"command": "ls", "workdir": "src", "timeout_ms": 5000, "env": {"DEBUG": "1"}},
        ),
    ],
)
def test_other_harness_shapes_map_onto_the_shell_fields(arguments, expected) -> None:
    assert normalize_shell_arguments(arguments) == expected


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (
            {"command": "ls", "mode": "background", "run_in_background": False},
            "run_in_background is false but mode asks for background; send one of them.",
        ),
        (
            {"command": "ls", "is_background": False, "mode": "background"},
            "is_background asks for foreground but mode asks for background; send one of them.",
        ),
        (
            {"command": "ls", "mode": "foreground", "yield_after": 0},
            "mode asks for foreground but yield_after asks for background; send one of them.",
        ),
        (
            {"command": "ls", "mode": "later"},
            "mode 'later' is not a mode. Pass run_in_background: true to run the command in "
            "the background, or omit both to wait for it.",
        ),
        ({"command": "ls", "background": "maybe"}, "background must be true or false."),
        ({"command": "ls", "commands": ["pwd"]}, "command and commands are both given; send one."),
        (
            {"command": "ls", "action": {"command": ["pwd"]}},
            "command is given twice with different values.",
        ),
        (
            {"command": "ls", "elevated": True},
            "it cannot raise permissions. Call again without elevated; if the command needs "
            "elevated rights, ask the user to run it.",
        ),
        (
            {"command": "ls", "sandbox_permissions": "require_escalated"},
            "it cannot raise permissions. Call again without sandbox_permissions;",
        ),
        (
            {"command": "ls", "require_user_approval": True},
            "it cannot ask the user for approval. Ask the user in your reply first, then "
            "call again without require_user_approval.",
        ),
        (
            {"command": "ls", "user": "root"},
            "commands run as the vBot user; call again without user.",
        ),
    ],
)
def test_calls_asking_for_a_different_effect_fail_with_the_fix(arguments, message) -> None:
    with pytest.raises(ValueError) as raised:
        normalize_shell_arguments(arguments)
    assert str(raised.value).startswith(NOT_RUN + message)


@pytest.mark.parametrize(
    ("platform", "argv", "command"),
    [
        ("linux", ["bash", "-c", "echo 'a b'"], "echo 'a b'"),
        ("linux", ["bash", "-lc", "ls -la | head -5"], "bash -lc 'ls -la | head -5'"),
        ("linux", ["bash", "--login", "-c", "echo ok"], "bash --login -c 'echo ok'"),
        ("linux", ["BASH", "-c", "pwd"], "BASH -c pwd"),
        ("linux", ["bash", "-C", "script.sh"], "bash -C script.sh"),
        ("linux", ["bash", "-c", "-c", "arg"], "bash -c -c arg"),
        ("linux", ["/bin/bash", "-c", "echo $HOME"], "/bin/bash -c 'echo $HOME'"),
        ("linux", ["/opt/my tools/bash"], "'/opt/my tools/bash'"),
        ("linux", ["./tool;other"], "'./tool;other'"),
        ("linux", ["ls", "-la", "my dir"], "ls -la 'my dir'"),
        ("linux", ["bash", "script.sh"], "bash script.sh"),
        ("win32", ["pwsh", "-NoProfile", "-Command", "Get-Date"], "Get-Date"),
        ("win32", ["pwsh.exe", "-c", "Get-Date | Out-String"], "Get-Date | Out-String"),
        (
            "win32",
            ["C:/Explicit/pwsh.exe", "-Command", "Get-Date"],
            "C:/Explicit/pwsh.exe -Command Get-Date",
        ),
        ("win32", ["C:/My Tools/pwsh.exe"], "& 'C:/My Tools/pwsh.exe'"),
        ("win32", ["./tool;other"], "& './tool;other'"),
        # Another shell is a program the Agent asked for, not the host shell.
        ("win32", ["bash", "-lc", "ls -la"], "bash -lc 'ls -la'"),
        ("win32", ["powershell", "-Command", "Get-Date"], "powershell -Command Get-Date"),
        ("win32", ["python", "-c", "print(1)"], "python -c 'print(1)'"),
        (
            "win32",
            [
                "mvn",
                "-Dmaven.test.skip=true",
                "-foo.bar",
                "--foo.bar=1",
                "-p:Configuration=Release",
            ],
            "mvn '-Dmaven.test.skip=true' '-foo.bar' --foo.bar=1 -p:Configuration=Release",
        ),
        ("win32", ["Get-Content", "-Path", "a.txt"], "Get-Content -Path a.txt"),
        ("win32", ["git", "log", "-n", "3", "--oneline"], "git log -n '3' --oneline"),
        ("win32", ["echo", "0x10", "it's"], "echo '0x10' 'it''s'"),
        # PowerShell also ends a single-quoted string at a typographic single quote.
        ("win32", ["echo", "user’s ‘x’; y"], "echo 'user’’s ‘‘x’’; y'"),
        (
            "win32",
            ["C:\\Program Files\\Tool\\tool.exe", "--flag"],
            "& 'C:\\Program Files\\Tool\\tool.exe' --flag",
        ),
        ("win32", ["./build.ps1", "-Release"], "./build.ps1 -Release"),
    ],
)
def test_argv_arrays_become_one_host_command_line(monkeypatch, platform, argv, command) -> None:
    monkeypatch.setattr(shell_arguments.sys, "platform", platform)
    assert normalize_shell_arguments({"command": argv}) == {"command": command}


# --- Timeouts --------------------------------------------------------------


@pytest.mark.parametrize(
    ("timeout", "timeout_ms", "seconds", "note"),
    [
        (None, None, None, None),
        (120, None, 120, None),
        (9000, None, 9000, None),
        (12345, None, 12345, None),
        (None, 5000, 5, None),
        (5, 5000, 5, None),
        (0.005, 5, 0.005, None),
        (
            120000,
            None,
            120,
            "timeout 120000 was read as milliseconds (120 s); timeout takes seconds.",
        ),
    ],
)
def test_timeout_is_read_in_seconds_unless_it_is_clearly_milliseconds(
    timeout, timeout_ms, seconds, note
) -> None:
    assert resolve_timeout(timeout, timeout_ms) == (seconds, note)


@pytest.mark.parametrize(("timeout", "timeout_ms"), [(120, 5000), (5, 5), (5000, 5000)])
def test_disagreeing_timeouts_fail_before_running(timeout: int, timeout_ms: int) -> None:
    with pytest.raises(ValueError):
        resolve_timeout(timeout, timeout_ms)


# --- env and env_keys ------------------------------------------------------


@pytest.mark.parametrize(
    ("env", "granted", "variables", "credentials", "secrets"),
    [
        (
            {"DEBUG": "1", "RETRIES": 3, "VERBOSE": True},
            (),
            {"DEBUG": "1", "RETRIES": "3", "VERBOSE": "true"},
            [],
            {},
        ),
        ({"API_TOKEN": "$API_TOKEN"}, ("API_TOKEN",), {}, ["API_TOKEN"], {}),
        ({"API_TOKEN": "${env:API_TOKEN}"}, ("API_TOKEN",), {}, ["API_TOKEN"], {}),
        ({"API_TOKEN": ""}, ("API_TOKEN",), {}, ["API_TOKEN"], {}),
        pytest.param(
            {"login_handle": "$login_handle"},
            ("LOGIN_HANDLE",),
            {},
            ["LOGIN_HANDLE"] if shell_arguments.sys.platform == "win32" else ["login_handle"],
            {},
            id="grant-follows-environment-case",
        ),
        # A reference to an ungranted variable keeps the value the command inherits.
        ({"HOME": "$HOME"}, (), {}, ["HOME"], {}),
        ({"PATH": "/tools/$PATH_SUFFIX"}, (), {"PATH": "/tools/$PATH_SUFFIX"}, [], {}),
        ({"KEYBOARD_LAYOUT": "de"}, (), {"KEYBOARD_LAYOUT": "de"}, [], {}),
        # A Secret reference alone becomes that Secret's value under any name.
        (
            {"PGPASSWORD": " {{secret:DB.password}} "},
            (),
            {},
            [],
            {"PGPASSWORD": "{{secret:DB.password}}"},
        ),
        ({"MAX_TOKENS": 4096}, (), {"MAX_TOKENS": "4096"}, [], {}),
    ],
)
def test_env_object_splits_into_variables_credentials_and_secrets(
    env, granted, variables, credentials, secrets
) -> None:
    assert split_env_object(env, frozenset(granted)) == (variables, credentials, secrets)


@pytest.mark.parametrize(
    ("env", "granted", "message"),
    [
        (
            {"SIGNING_KEYS": "abc123secret"},
            (),
            "env sets SIGNING_KEYS to a value written in the call,",
        ),
        # A number under a password name can be the password, a granted name never a setting.
        ({"DB_PASSWORD": "123456"}, (), "env sets DB_PASSWORD to a value written in the call,"),
        ({"MAX_TOKENS": "4096"}, ("MAX_TOKENS",), "env sets MAX_TOKENS to a value written"),
        (
            {"API_TOKEN": "abc123secret"},
            ("API_TOKEN",),
            "env sets API_TOKEN to a value written in the call, and vBot does not pass "
            "credential values written in Tool calls. API_TOKEN is a granted credential: "
            'pass env_keys: ["API_TOKEN"] and leave it out of env.',
        ),
        (
            {"OPENAI_API_KEY": "abc123secret"},
            ("API_TOKEN", "GH_TOKEN"),
            "env sets OPENAI_API_KEY to a value written in the call, and vBot does not pass "
            "credential values written in Tool calls. Granted credentials for env_keys: "
            "API_TOKEN, GH_TOKEN. If OPENAI_API_KEY is not a secret, set it inside the "
            "command instead.",
        ),
        (
            {"db-password": "abc123secret"},
            (),
            "env sets db-password to a value written in the call, and vBot does not pass "
            "credential values written in Tool calls. No credentials are granted to this "
            "Agent; ask the user if the command needs one. If db-password is not a secret, "
            "set it inside the command instead.",
        ),
        ({"VBOT_RUN_AGENT_ID": "other"}, (), "env cannot set VBOT_RUN_AGENT_ID;"),
        # A reference inside other text would put the value where it can leak.
        ({"URL": "https://{{secret:DB.password}}@host"}, (), "env value for URL contains"),
        ({"A=B": "1"}, (), "env has an invalid variable name: 'A=B'."),
        ({"DEBUG": {"level": 1}}, (), "env value for DEBUG must be a string."),
    ],
)
def test_env_object_refuses_written_credentials_and_reserved_names(env, granted, message) -> None:
    with pytest.raises(ValueError) as raised:
        split_env_object(env, frozenset(granted))
    assert str(raised.value).startswith(NOT_RUN + message)
    assert "abc123secret" not in str(raised.value)


# --- Display ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("arguments", "kind", "value", "detail"),
    [
        ({"cmd": "git status"}, "command", "git status", None),
        ({"command": "ls", "explanation": "List files"}, "description", "List files", "ls"),
        ({"action": {"command": ["ls"]}}, "command", "ls", None),
        ({"command": "ls", "cmd": "pwd", "title": "Inspect"}, "description", "Inspect", None),
        # A call that fails validation still shows what it tried to run.
        ({"script": "ls", "user": "root"}, "command", "ls", None),
        (
            {"commands": ["pwd", "ls"], "title": "List here", "mode": "invalid"},
            "description",
            "List here",
            None,
        ),
        (
            {
                "action": {
                    "type": "exec",
                    "argv": ["git", "show", "a b"],
                    "require_user_approval": True,
                }
            },
            "command",
            "git show 'a b'",
            None,
        ),
    ],
)
def test_activity_row_shows_the_command_in_any_shape(arguments, kind, value, detail) -> None:
    (part,) = shell_display_parts(arguments)
    assert (part.kind, part.value) == (kind, value)
    # The command stays copyable, also behind a description standing in for it.
    command = value if kind == "command" else detail
    assert part.copyable is (command is not None)
    assert part.detail == detail
    if detail:
        assert part.detail_kind == "command"
    assert shell_detail_blocks(arguments, None) == (
        [{"type": "text", "label": "command", "text": command}] if command else []
    )

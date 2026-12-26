from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace
from typing import override

import pytest

from cli.application import _service_prerequisites as prerequisites
from cli.application._service_prerequisites import ActionRequiredError, Commands, ContainerRuntime


class RuntimeCommands(Commands):
    def __init__(self, endpoint="unix:///var/run/docker.sock"):
        self.endpoint = endpoint
        self.calls = []
        self.connections = "[]"
        self.connection_exit = 0
        self.docker_ready = True

    @override
    def run(self, args: list[str], *, timeout: float = 30) -> subprocess.CompletedProcess[str]:
        del timeout
        self.calls.append(args)
        output = "{}"
        if args[1:3] == ["context", "inspect"]:
            output = json.dumps(
                [{"Name": "local", "Endpoints": {"docker": {"Host": self.endpoint}}}]
            )
        elif args[0] == "docker" and "info" in args and not self.docker_ready:
            return subprocess.CompletedProcess(args, 1, "", "")
        elif args[1:4] == ["system", "connection", "list"]:
            return subprocess.CompletedProcess(args, self.connection_exit, self.connections, "")
        elif args[1:3] == ["machine", "list"]:
            output = "[]"
        elif args[1:3] == ["machine", "start"]:
            self.connections = json.dumps([{"Name": args[-1], "URI": "ssh://user@127.0.0.1:1234"}])
        return subprocess.CompletedProcess(args, 0, output, "")


@pytest.mark.parametrize(
    "endpoint,accepted",
    [
        ("unix:///var/run/docker.sock", True),
        ("npipe:////./pipe/docker_engine", True),
        (r"npipe://\\.\pipe\docker_engine", True),
        ("npipe:////another-host/pipe/docker_engine", False),
        (r"npipe://\\another-host\pipe\docker_engine", False),
        ("npipe://another-host/pipe/docker_engine", False),
        ("npipe:////localhost/pipe/docker_engine", False),
        ("npipe:////./pipe/docker_engine%2fremote", False),
        ("unix://another-host/var/run/docker.sock", False),
        ("ssh://another.example", False),
        ("tcp://127.0.0.1:2375", False),
    ],
)
def test_runtime_discovery_only_uses_local_container_endpoints(monkeypatch, endpoint, accepted):
    monkeypatch.setattr(
        prerequisites, "executable", lambda name: name if name == "docker" else None
    )
    commands = RuntimeCommands(endpoint)
    found = prerequisites.discover_runtime(commands)
    assert (found is not None) is accepted
    assert any("info" in call for call in commands.calls) is accepted


@pytest.mark.parametrize(
    "connections,exit_code,saved",
    [
        ("[]", 1, None),
        ("bad json", 0, None),
        ("{}", 0, None),
        ('[{"Name":"local","URI":"ssh://localhost"}]', 0, None),
        ('[{"Name":"remote","Default":true,"URI":"ssh://another.example"}]', 0, None),
        ("[]", 0, "saved"),
        ('[{"Name":"saved","URI":"ssh://another.example"}]', 0, "saved"),
        ('[{"Name":"saved","URI":"ssh://["}]', 0, "saved"),
        ('[{"Name":"saved","URI":"ssh://user:password@localhost"}]', 0, "saved"),
        ('[{"Name":"saved","URI":"ssh://localhost?token=credential"}]', 0, "saved"),
        ('[{"Name":"saved","URI":"ssh://localhost","Identity":{}}]', 0, "saved"),
    ],
)
def test_windows_podman_requires_verified_connection_before_probe(
    monkeypatch, connections, exit_code, saved
):
    monkeypatch.setattr(prerequisites, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(prerequisites, "executable", lambda name: name)
    commands = RuntimeCommands()
    commands.connections = connections
    commands.connection_exit = exit_code
    with pytest.raises(ActionRequiredError):
        prerequisites.discover_runtime(
            commands, preferred="podman", saved_options=("--connection", saved) if saved else None
        )
    assert commands.calls == [["podman", "system", "connection", "list", "--format", "json"]]


def test_windows_prefers_stopped_local_docker_over_an_unbound_remote_podman_default(monkeypatch):
    monkeypatch.setattr(prerequisites, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(prerequisites, "executable", lambda name: name)
    commands = RuntimeCommands()
    commands.docker_ready = False
    commands.connections = '[{"Name":"remote","URI":"ssh://another.example","Default":true}]'
    runtime = prerequisites.discover_runtime(commands)
    assert runtime is not None and runtime.kind == "docker" and not runtime.ready
    commands.connection_exit = 1
    with pytest.raises(ActionRequiredError):
        prerequisites.discover_runtime(commands)
    assert all(
        call[1:4] == ["system", "connection", "list"]
        for call in commands.calls
        if call[0] == "podman"
    )


def test_windows_podman_selects_an_explicit_local_connection(monkeypatch):
    monkeypatch.setattr(prerequisites, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(prerequisites, "executable", lambda name: name)
    commands = RuntimeCommands()
    commands.connections = json.dumps(
        [
            {"Name": "other", "URI": "ssh://localhost", "Default": True},
            {"Name": "saved", "URI": "ssh://user@[::1]:1234"},
        ]
    )
    default = prerequisites.discover_runtime(commands, preferred="podman")
    assert default is not None and default.options == ("--connection", "other")
    saved = prerequisites.discover_runtime(
        commands, preferred="podman", saved_options=("--connection", "saved")
    )
    assert saved is not None and saved.options == ("--connection", "saved")
    assert [call[1:3] for call in commands.calls if "info" in call] == [
        ["--url", "ssh://localhost"],
        ["--url", "ssh://user@[::1]:1234"],
    ]
    commands.calls.clear()
    with pytest.raises(ActionRequiredError):
        prerequisites.prepare_runtime(
            commands, ContainerRuntime("podman", "podman", saved.options), machine="vbot-test"
        )
    assert not commands.calls


def test_windows_machine_setup_preserves_default_connection(monkeypatch):
    monkeypatch.setattr(prerequisites, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(prerequisites, "executable", lambda name: name)
    commands = RuntimeCommands()
    pending = prerequisites.discover_runtime(commands, preferred="podman")
    assert pending is not None and not pending.ready
    assert all("info" not in call for call in commands.calls)
    runtime = prerequisites.prepare_runtime(commands, pending, machine="vbot-test")
    assert runtime.options == ("--connection", "vbot-test")
    assert commands.calls[-2:] == [
        ["podman", "system", "connection", "list", "--format", "json"],
        ["podman", "--url", "ssh://user@127.0.0.1:1234", "info", "--format", "json"],
    ]
    init = next(call for call in commands.calls if call[1:3] == ["machine", "init"])
    start = next(call for call in commands.calls if call[1:3] == ["machine", "start"])
    assert "--update-connection=false" in init
    assert "--update-connection=false" in start
    assert all(call[-1] == "vbot-test" for call in [init, start])


@pytest.mark.parametrize("changed", [False, True])
def test_existing_windows_docker_is_started_with_a_bounded_desktop_command(monkeypatch, changed):
    monkeypatch.setattr(prerequisites, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(prerequisites, "executable", lambda name: name)
    commands = RuntimeCommands()
    stopped = ContainerRuntime(
        "docker", "docker", ("--context", "local"), endpoint=commands.endpoint
    )
    if changed:
        commands.endpoint = "unix:///changed.sock"
        with pytest.raises(ActionRequiredError):
            prerequisites.prepare_runtime(commands, stopped, machine="vbot-test")
    else:
        runtime = prerequisites.prepare_runtime(commands, stopped, machine="vbot-test")
        assert runtime.ready
    assert commands.calls == [
        ["docker", "desktop", "start", "--timeout", "120"],
        ["docker", "context", "inspect", "local"],
        ["docker", "--host", commands.endpoint, "info", "--format", "json"],
    ]


def test_windows_install_does_not_adopt_an_unreviewed_podman_connection(monkeypatch):
    monkeypatch.setattr(prerequisites, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(prerequisites, "executable", lambda name: name)
    commands = RuntimeCommands()
    commands.connections = '[{"Name":"other","URI":"ssh://localhost","Default":true}]'
    with pytest.raises(ActionRequiredError):
        prerequisites.prepare_runtime(
            commands, None, machine="vbot-test", package=["winget", "install", "Podman.CLI"]
        )
    assert commands.calls == [
        ["winget", "install", "Podman.CLI"],
        ["podman", "system", "connection", "list", "--format", "json"],
        ["podman", "--url", "ssh://localhost", "info", "--format", "json"],
    ]

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import override

import pytest

from cli.application import _service_prerequisites as prerequisites
from cli.application import services
from cli.application._service_prerequisites import ActionRequiredError, Commands, ContainerRuntime
from cli.application.services import ManagedService
from cli.application.state import ApplicationError, Installation
from core.storage import StorageManager


class ContainerCommands(Commands):
    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.containers: dict[str, dict] = {}
        self.image = "sha256:" + "a" * 64
        self.connections: list[dict] = []
        self.machine_running = True
        self.context = "first"
        self.endpoint = "unix:///first.sock"

    @override
    def run(self, args: list[str], *, timeout: float = 30) -> subprocess.CompletedProcess[str]:
        del timeout
        self.calls.append(args)
        command = args[1:]
        if command[0] in {"--host", "--url"}:
            command = command[2:]
            if command[0] == "--identity":
                command = command[2:]
        output = ""
        if command[:2] == ["context", "inspect"]:
            context = {"Name": self.context, "Endpoints": {"docker": {"Host": self.endpoint}}}
            output = json.dumps([context] if self.context else [])
        elif command[:3] == ["system", "connection", "list"]:
            output = json.dumps(self.connections)
        elif command[:2] == ["machine", "list"]:
            output = json.dumps(
                [
                    {"Name": item["Name"], "Running": self.machine_running}
                    for item in self.connections
                ]
            )
        elif command[:2] == ["machine", "start"]:
            self.machine_running = True
        elif command[0] == "info" and not self.machine_running:
            return subprocess.CompletedProcess(args, 1, "", "")
        elif command[:2] == ["container", "ls"]:
            output = "\n".join(self.containers)
        elif command[:2] == ["container", "inspect"]:
            output = json.dumps([self.containers[command[2]]])
        elif command[:2] == ["image", "inspect"]:
            output = json.dumps([{"Id": self.image}])
        elif command[0] == "create":
            name = command[command.index("--name") + 1]
            labels = dict(
                command[i + 1].split("=", 1) for i, part in enumerate(command) if part == "--label"
            )
            self.containers[name] = {
                "Config": {"Labels": labels},
                "State": {"Running": False},
                "Image": command[-1],
            }
        elif command[0] == "rename":
            self.containers[command[2]] = self.containers.pop(command[1])
        elif command[0] in {"start", "stop"}:
            self.containers[command[1]]["State"]["Running"] = command[0] == "start"
        elif command[0] == "rm":
            self.containers.pop(command[-1])
        return subprocess.CompletedProcess(args, 0, output, "")


@pytest.fixture
def managed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    install = Installation(
        tmp_path / "install", "server", "127.0.0.1", 22332, str(tmp_path / "data")
    )
    install.root.mkdir()
    commands = ContainerCommands()
    service = ManagedService(install, commands=commands)
    runtime = ContainerRuntime(
        "docker", "docker", ("--context", commands.context), ready=True, endpoint=commands.endpoint
    )
    monkeypatch.setattr(services, "discover_runtime", lambda *args, **kwargs: runtime)
    monkeypatch.setattr(
        services, "package_command", lambda: ["package-manager", "install", "podman"]
    )
    monkeypatch.setattr(ManagedService, "_probe", staticmethod(lambda url: None))
    return service, commands


def install_service(service: ManagedService) -> str:
    plan = service.status()["plan"]
    service.admit("install", plan_id=plan["id"], allow_prerequisites=False)
    url = service.execute("install", plan_id=plan["id"], allow_prerequisites=False)
    service.finish()
    assert url is not None
    return url


def test_service_install_is_local_owned_repeatable_and_status_observes_container(managed):
    service, commands = managed
    url = install_service(service)
    creation = next(call for call in commands.calls if call[3] == "create")
    assert creation[creation.index("--publish") + 1] == f"127.0.0.1:{url.rsplit(':', 1)[1]}:8080"
    assert creation[-1] == commands.image
    assert service.status()["running"] is True
    commands.containers[service.name]["State"]["Running"] = False
    assert service.status()["running"] is False
    install_service(service)
    assert len([call for call in commands.calls if call[3] == "create"]) == 1
    configuration = (service.directory / "settings.yml").read_text()
    assert "formats: [html, json]" in configuration
    assert "limiter: false" in configuration


def test_service_requires_reviewed_plan_and_explicit_prerequisite_consent(managed, monkeypatch):
    service, commands = managed
    plan_id = service.status()["plan"]["id"]
    monkeypatch.setattr(services, "discover_runtime", lambda *args, **kwargs: None)
    with pytest.raises(ApplicationError):
        service.admit("install", plan_id=plan_id, allow_prerequisites=True)
    current = service.status()["plan"]
    assert current["requires_prerequisites"]
    with pytest.raises(ActionRequiredError):
        service.admit("install", plan_id=current["id"], allow_prerequisites=False)
    assert not service.record_path.exists()
    assert all(call[3] == "container" for call in commands.calls)


@pytest.mark.parametrize(
    "action,change",
    [("install", "context"), ("update", "endpoint"), ("update", "missing")],
)
def test_service_execution_rechecks_the_docker_target_before_mutation(
    managed, monkeypatch, action, change
):
    service, commands = managed
    monkeypatch.setattr(
        prerequisites, "executable", lambda name: "docker" if name == "docker" else None
    )
    monkeypatch.setattr(services, "discover_runtime", prerequisites.discover_runtime)
    if action == "update":
        install_service(service)
    else:
        # An interruption after preparing Docker can leave only the runtime kind.
        service.save(service.read(), runtime="docker", machine="")
    plan_id = service.status()["plan"]["id"]
    service.admit(action, plan_id=plan_id, allow_prerequisites=True)
    commands.calls.clear()
    if change == "endpoint":
        commands.endpoint = "unix:///changed.sock"
    else:
        commands.context = "second" if change == "context" else ""
    with pytest.raises(ActionRequiredError):
        service.execute(action, plan_id=plan_id, allow_prerequisites=True)
    record = service.read()
    assert record["state"] == "action_required"
    assert record.get("runtime_options") == (["--context", "first"] if action == "update" else None)
    assert commands.calls[0][:3] == ["docker", "context", "inspect"]
    assert all("info" in call for call in commands.calls[1:])
    if change == "missing":
        with pytest.raises(ActionRequiredError):
            service.status()
    else:
        assert service.status()["plan"]["id"] != plan_id


@pytest.mark.parametrize("kind", ["docker", "podman"])
def test_service_pins_the_reviewed_endpoint_when_the_name_moves_before_pull(
    managed, monkeypatch, kind
):
    service, commands = managed
    monkeypatch.setattr(prerequisites, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(prerequisites, "executable", lambda name: name if name == kind else None)
    monkeypatch.setattr(services, "discover_runtime", prerequisites.discover_runtime)
    if kind == "docker":
        target = ["--host", commands.endpoint]
        saved = ["--context", commands.context]
    else:
        connection = {
            "Name": "local",
            "URI": "ssh://user@localhost:1234",
            "Identity": "C:/local key",
        }
        commands.connections = [connection]
        target = ["--url", connection["URI"], "--identity", connection["Identity"]]
        saved = ["--connection", connection["Name"]]
    service.save(service.read(), runtime=kind, runtime_options=saved, port=18888, installed=True)
    plan_id = service.status()["plan"]["id"]
    service.admit("update", plan_id=plan_id, allow_prerequisites=False)
    commands.calls.clear()
    run = commands.run

    def retarget(args, **kwargs):
        result = run(args, **kwargs)
        if "ls" in args:
            if kind == "docker":
                commands.endpoint = "unix:///second.sock"
            else:
                commands.connections[0].update(
                    URI="ssh://user@localhost:5678", Identity="C:/other key"
                )
        return result

    with monkeypatch.context() as execution:
        execution.setattr(commands, "run", retarget)
        service.execute("update", plan_id=plan_id, allow_prerequisites=False)
    assert any("pull" in call for call in commands.calls)
    assert all(call[1 : 1 + len(target)] == target for call in commands.calls[1:])
    assert service.read()["runtime_options"] == saved
    if kind == "podman":
        # Changing just the identity also requires a fresh plan.
        commands.connections[0]["URI"] = target[1]
    status = service.status()
    assert status["plan"]["id"] != plan_id
    public = service.record_path.read_text() + json.dumps(status)
    assert all(value not in public for value in target[1::2])


def test_service_executes_only_the_reviewed_package_command(managed, monkeypatch):
    service, commands = managed
    monkeypatch.setattr(services, "discover_runtime", lambda *args, **kwargs: None)
    plan_id = service.status()["plan"]["id"]
    service.admit("install", plan_id=plan_id, allow_prerequisites=True)
    monkeypatch.setattr(services, "package_command", lambda: ["other-manager", "install", "podman"])
    with pytest.raises(ActionRequiredError):
        service.execute("install", plan_id=plan_id, allow_prerequisites=True)
    assert not commands.calls
    plan_id = service.status()["plan"]["id"]
    service.admit("install", plan_id=plan_id, allow_prerequisites=True)
    monkeypatch.setattr(prerequisites, "discover_runtime", lambda *args, **kwargs: None)
    with pytest.raises(ActionRequiredError):
        service.execute("install", plan_id=plan_id, allow_prerequisites=True)
    assert commands.calls == [["other-manager", "install", "podman"]]


@pytest.mark.parametrize("action", ["install", "start", "stop", "update", "remove"])
def test_service_never_mutates_foreign_container(managed, action):
    service, commands = managed
    plan_id = service.status()["plan"]["id"]
    commands.containers[service.name] = {"Config": {"Labels": {}}, "State": {"Running": True}}
    with pytest.raises(ApplicationError):
        service.execute(action, plan_id=plan_id, allow_prerequisites=False)
    assert commands.containers[service.name]["State"]["Running"] is True
    assert all(call[3] == "container" for call in commands.calls)


def test_service_failed_update_restores_working_container(managed, monkeypatch):
    service, commands = managed
    install_service(service)
    old_image = commands.image
    commands.image = "sha256:" + "b" * 64

    def refuse(url):
        raise ActionRequiredError("Test search unavailable")

    monkeypatch.setattr(ManagedService, "_probe", staticmethod(refuse))
    plan_id = service.status()["plan"]["id"]
    service.admit("update", plan_id=plan_id, allow_prerequisites=False)
    with pytest.raises(ActionRequiredError):
        service.execute("update", plan_id=plan_id, allow_prerequisites=False)
    assert commands.containers[service.name]["Image"] == old_image
    assert commands.containers[service.name]["State"]["Running"] is True
    assert service.name + "-previous" not in commands.containers
    assert service.status()["state"] == "action_required"


def test_service_resume_reconciles_interrupted_replacement_and_keeps_unknown_fields(managed):
    service, commands = managed
    install_service(service)
    commands.containers[service.name + "-previous"] = commands.containers.pop(service.name)
    record = service.read()
    service.save(record, state="running", phase="container", future={"retained": True})
    status = service.status()
    assert status["state"] == "action_required"
    service.execute("install", plan_id=status["plan"]["id"], allow_prerequisites=False)
    service.finish()
    assert service.read()["future"] == {"retained": True}
    assert list(commands.containers) == [service.name]


def test_service_remove_only_removes_owned_containers_and_keeps_runtime(managed):
    service, commands = managed
    install_service(service)
    commands.containers["another-service"] = {"Config": {"Labels": {}}, "State": {"Running": True}}
    service.execute("remove", allow_prerequisites=False)
    service.finish()
    assert list(commands.containers) == ["another-service"]
    assert service.read()["installed"] is False
    assert service.read()["desired_running"] is False
    assert all(
        not (call[3:5] == ["image", "rm"] or call[1] == "machine") for call in commands.calls
    )
    assert (service.directory / "settings.yml").is_file()


def test_service_resumes_machine_initialization_without_a_default_connection(managed, monkeypatch):
    service, commands = managed
    monkeypatch.setattr(prerequisites, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(
        prerequisites, "executable", lambda name: None if name == "docker" else name
    )
    monkeypatch.setattr(services, "discover_runtime", prerequisites.discover_runtime)
    service.save(service.read(), action="install", state="running", phase="prerequisites")
    commands.connections = [{"Name": service.machine, "URI": "ssh://user@localhost:1234"}]
    commands.machine_running = False
    status = service.status()
    assert status["state"] == "action_required" and status["plan"]["requires_prerequisites"]
    plan_id = status["plan"]["id"]
    service.admit("install", plan_id=plan_id, allow_prerequisites=True)
    service.execute("install", plan_id=plan_id, allow_prerequisites=True)
    record = service.read()
    assert record["installed"] and record["machine"] == service.machine
    assert record["runtime_options"] == ["--connection", service.machine]
    assert [call for call in commands.calls if call[1] == "machine" and call[2] != "list"] == [
        ["podman", "machine", "start", "--update-connection=false", service.machine]
    ]


@pytest.mark.parametrize("action", ["remove", "uninstall"])
@pytest.mark.parametrize("owned_machine", [False, True])
def test_service_removal_never_falls_back_from_a_missing_podman_connection(
    managed, monkeypatch, action, owned_machine
):
    service, commands = managed
    monkeypatch.setattr(prerequisites, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(prerequisites, "executable", lambda name: name)
    monkeypatch.setattr(services, "discover_runtime", prerequisites.discover_runtime)
    monkeypatch.setattr(services, "Commands", lambda: commands)
    record = service.read()
    if owned_machine:
        record["machine"] = service.machine
    else:
        record["runtime_options"] = ["--connection", "saved"]
    service.save(record, installed=True, port=18888, runtime="podman")
    commands.connections = [{"Name": "other", "URI": "ssh://localhost", "Default": True}]
    with pytest.raises(ActionRequiredError):
        if action == "remove":
            service.execute("remove", allow_prerequisites=False)
        else:
            services.remove_for_uninstall(service.install)
    assert service.read()["installed"] is True
    assert commands.calls == [["podman", "system", "connection", "list", "--format", "json"]]


@pytest.mark.parametrize(
    "phase,container_possible",
    [
        ("queued", False),
        ("prerequisites", False),
        ("download", False),
        ("container", True),
        ("installed", True),
        ("removed", False),
    ],
)
def test_service_uninstall_requires_runtime_only_for_possible_owned_containers(
    managed, monkeypatch, phase, container_possible
):
    service, _commands = managed
    if phase in {"installed", "removed"}:
        install_service(service)
        if phase == "removed":
            service.admit("remove", plan_id=None, allow_prerequisites=False)
            service.execute("remove", allow_prerequisites=False)
            service.finish()
    else:
        record = service.read()
        service.save(record, action="install", state="failed", phase=phase)
        if phase == "container":
            service.save(record, port=18888)
        # Admission resets the phase even if a prior attempt may have created a container.
        service.admit("install", plan_id=service.status()["plan"]["id"], allow_prerequisites=False)
    monkeypatch.setattr(services, "discover_runtime", lambda *args, **kwargs: None)
    if container_possible:
        with pytest.raises(ApplicationError):
            services.remove_for_uninstall(service.install)
    else:
        services.remove_for_uninstall(service.install)
        assert service.read()["installed"] is False
    assert service.record_path.exists()


@pytest.mark.parametrize(
    "selection",
    [
        "owned",
        "defaults",
        "provider_changed",
        "url_changed",
        "changed_during_patch",
        "already_removed",
        "failed_restore",
    ],
)
def test_service_uninstall_restores_only_the_owned_search_selection(
    managed, monkeypatch, selection
):
    service, commands = managed
    url = install_service(service)
    monkeypatch.setattr(services, "Commands", lambda: commands)
    record = service.read()
    before = (
        {}
        if selection == "defaults"
        else {"provider": "brave", "base_url": "https://prior.example"}
    )
    service.save(record, search_before=before)
    storage = StorageManager(service.install.server_data_directory)
    storage.ensure_directories()
    raw = {
        "web_search": {
            "provider": "searxng",
            "searxng": {"base_url": url, "future_option": "kept"},
        },
        "future_setting": True,
    }
    if selection == "provider_changed":
        raw["web_search"]["provider"] = "tavily"
    elif selection == "url_changed":
        raw["web_search"]["searxng"]["base_url"] = "https://user.example"
    storage.save_settings(raw)
    if selection == "changed_during_patch":
        patch = StorageManager.patch_settings

        def change_first(self, operations, **kwargs):
            raw["web_search"]["provider"] = "tavily"
            storage.save_settings(raw)
            return patch(self, operations, **kwargs)

        monkeypatch.setattr(StorageManager, "patch_settings", change_first)
    elif selection == "already_removed":
        service.admit("remove", plan_id=None, allow_prerequisites=False)
        service.execute("remove", allow_prerequisites=False)
        service.finish()
        monkeypatch.setattr(services, "discover_runtime", lambda *args, **kwargs: None)
    elif selection == "failed_restore":
        original = storage.settings_path.read_text()
        storage.settings_path.write_text("{")
        with pytest.raises(ApplicationError, match="restore web search"):
            services.remove_for_uninstall(service.install)
        assert not commands.containers
        assert service.read()["search_before"] == before
        assert storage.settings_path.read_text() == "{"
        storage.settings_path.write_text(original)
        monkeypatch.setattr(services, "discover_runtime", lambda *args, **kwargs: None)
    services.remove_for_uninstall(service.install)
    actual = json.loads(storage.settings_path.read_text())
    search = actual["web_search"]
    if selection in {"owned", "defaults", "already_removed", "failed_restore"}:
        assert search.get("provider") == before.get("provider")
        assert search["searxng"].get("base_url") == before.get("base_url")
        assert "search_before" not in service.read()
    else:
        assert search == raw["web_search"]
    assert search["searxng"]["future_option"] == "kept"
    assert actual["future_setting"] is True
    assert not commands.containers

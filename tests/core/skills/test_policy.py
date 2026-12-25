"""Tests for the validated Skill Policy service."""

import json
import logging
from pathlib import Path

import pytest

import core.skills.policy as policy_module
from core.database import older_format_hint
from core.skills.policy import (
    POLICY_FORMAT_VERSION,
    SkillPackageRef,
    SkillPolicy,
    SkillPolicyError,
    SkillPolicyService,
    validate_skill_policy_file,
)
from core.storage.storage import StorageManager

DEPLOY = SkillPackageRef("home", "deploy")


@pytest.fixture
def storage(tmp_path: Path) -> StorageManager:
    return StorageManager(data_dir=tmp_path / "data")


def policy_path(storage: StorageManager) -> Path:
    return storage.data_dir / "skills" / "policy.json"


def write_policy(storage: StorageManager, document: object) -> Path:
    path = policy_path(storage)
    path.parent.mkdir(parents=True)
    if isinstance(document, bytes):
        path.write_bytes(document)
    else:
        path.write_text(json.dumps(document), encoding="utf-8")
    return path


class TestLoad:
    def test_missing_file_means_empty_policy(self, storage: StorageManager) -> None:
        service = SkillPolicyService(storage)

        assert service.load() == SkillPolicy()
        assert service.validation_diagnostics() == []

    def test_warm_policy_reads_and_validates_changed_content(
        self, storage: StorageManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = write_policy(
            storage,
            {"format_version": POLICY_FORMAT_VERSION, "shared": {"main": {"deploy": ["two"]}}},
        )
        service = SkillPolicyService(storage)
        validate = policy_module._validate_policy_document
        validations = []

        def count_validation(data):
            validations.append(data)
            return validate(data)

        monkeypatch.setattr(policy_module, "_validate_policy_document", count_validation)
        shared = service.load().unconfirmed["main"]
        assert isinstance(shared, dict)
        shared.clear()
        assert service.load().unconfirmed["main"] == {"deploy": frozenset({"two"})}
        assert service.validation_diagnostics() == []
        assert len(validations) == 1

        with monkeypatch.context() as blocked:

            def unavailable(_path: Path) -> str:
                raise PermissionError("test-owned read violation")

            blocked.setattr(policy_module, "read_replaced_text", unavailable)
            assert service.load() == SkillPolicy()
        path.write_text(
            path.read_text(encoding="utf-8").replace('"two"', '"six"'), encoding="utf-8"
        )
        assert service.load().unconfirmed["main"] == {"deploy": frozenset({"six"})}
        assert len(validations) == 2

        # A malformed or incomplete proof cannot switch a disabled package back on.
        original = {
            "format_version": 1,
            "disabled_packages": {"home": ["deploy"]},
            "share_bindings": [["main", "deploy", "six"]],
        }
        path.write_text(json.dumps(original), encoding="utf-8")
        assert service.load() == SkillPolicy(disabled_packages=frozenset({DEPLOY}))
        assert service.validation_diagnostics()
        with pytest.raises(SkillPolicyError):
            service.set_shared("main", "deploy", shared=True, receivers=["six"])
        assert json.loads(path.read_text(encoding="utf-8")) == original

    def test_loads_valid_document_as_written(self, storage: StorageManager) -> None:
        # The policy knows no roster: owners and Skills that no longer exist stay
        # as written; staleness is resolved where the live Agents are known.
        write_policy(
            storage,
            {
                "format_version": POLICY_FORMAT_VERSION,
                "disabled_packages": {
                    "home": ["deploy"],
                    "bundled": ["pdf"],
                    "extensions": {"computer-use": ["computer-use"]},
                    "folders": {"~/team-skills": ["review"]},
                    "agents": {"ghost-agent": ["notes"]},
                },
                "shared": {
                    "ghost-agent": {"deploy": ["two"]},
                    "main": {"vanished-skill": ["two"], "review": ["two", "three"]},
                },
            },
        )
        service = SkillPolicyService(storage)

        policy = service.load()

        assert policy.disabled_packages == {
            DEPLOY,
            SkillPackageRef("bundled", "pdf"),
            SkillPackageRef("extension", "computer-use", "computer-use"),
            SkillPackageRef("folder", "review", "~/team-skills"),
            SkillPackageRef("agent", "notes", "ghost-agent"),
        }
        assert not policy.shared
        assert policy.unconfirmed == {
            "ghost-agent": {"deploy": frozenset({"two"})},
            "main": {
                "vanished-skill": frozenset({"two"}),
                "review": frozenset({"two", "three"}),
            },
        }
        assert service.validation_diagnostics() == []

    @pytest.mark.parametrize(
        ("document", "message"),
        [
            pytest.param(b"{not json", "Cannot read skill policy", id="malformed-json"),
            pytest.param({"version": 2, "disabled": []}, older_format_hint(), id="generation-1"),
            pytest.param(
                {"format_version": 2, "disabled": []}, "written by a newer vBot", id="newer"
            ),
            pytest.param(
                {
                    "format_version": POLICY_FORMAT_VERSION,
                    "shared": {"owner": {"deploy": [42]}},
                },
                "must be a string",
                id="non-string-receiver",
            ),
            pytest.param(
                {
                    "format_version": POLICY_FORMAT_VERSION,
                    "disabled_packages": {"agents": ["main"]},
                },
                "must be an object keyed by agent",
                id="unkeyed-private-packages",
            ),
        ],
    )
    def test_invalid_document_is_ignored_as_a_whole_with_diagnostics(
        self,
        storage: StorageManager,
        caplog: pytest.LogCaptureFixture,
        document: object,
        message: str,
    ) -> None:
        path = write_policy(storage, document)
        service = SkillPolicyService(storage)

        with caplog.at_level("WARNING", logger="vbot.skills"):
            policy = service.load()

        assert policy == SkillPolicy()
        assert any(message in item for item in service.validation_diagnostics())
        assert any(str(path) in logged for logged in caplog.messages)

    def test_an_invalid_file_is_logged_once_per_version_and_when_it_is_usable_again(
        self, storage: StorageManager, caplog: pytest.LogCaptureFixture
    ) -> None:
        # Every registry rebuild re-reads the policy; the log reports changes only.
        path = write_policy(storage, {"format_version": 2, "disabled": []})
        service = SkillPolicyService(storage)

        def levels_of_loads() -> list[int]:
            caplog.clear()
            with caplog.at_level("INFO", logger="vbot.skills"):
                service.load()
                service.load()
            return [record.levelno for record in caplog.records]

        assert levels_of_loads() == [logging.WARNING]
        path.write_text(json.dumps({"format_version": 2, "disabled": ["x"]}), encoding="utf-8")
        assert levels_of_loads() == [logging.WARNING]
        path.write_text(json.dumps({"format_version": POLICY_FORMAT_VERSION}), encoding="utf-8")
        assert levels_of_loads() == [logging.INFO]

    def test_unknown_keys_warn_but_still_load(self, storage: StorageManager) -> None:
        write_policy(storage, {"format_version": POLICY_FORMAT_VERSION, "legacy_flag": True})
        service = SkillPolicyService(storage)

        assert service.load() == SkillPolicy()
        assert any("unknown key" in message for message in service.validation_diagnostics())

    def test_unusable_names_are_left_out_with_warnings(self, storage: StorageManager) -> None:
        path = write_policy(
            storage,
            {
                "format_version": POLICY_FORMAT_VERSION,
                "disabled_packages": {
                    "home": ["bad name!", "good-name"],
                    "agents": {"Not An Id": ["notes"]},
                },
                "shared": {"owner": {"also bad!": ["two"], "deploy": ["Not An Id"]}},
            },
        )
        service = SkillPolicyService(storage)

        policy = service.load()

        # Unusable entries drop out of the effective sets; their siblings load.
        assert policy.disabled_packages == {SkillPackageRef("home", "good-name")}
        assert not policy.shared
        assert policy.unconfirmed == {}
        messages = service.validation_diagnostics()
        assert sum("ignoring unusable skill name" in message for message in messages) == 2
        # The doctor check reports the same entries as warnings of a usable file.
        report = validate_skill_policy_file(path)
        assert report.ok
        assert [diagnostic.path for diagnostic in report.diagnostics] == [
            "$.disabled_packages.home[0]",
            "$.disabled_packages.agents['Not An Id']",
            "$.shared.owner['also bad!']",
            "$.shared.owner.deploy[0]",
        ]


class TestMutations:
    @pytest.mark.parametrize("operation", ["disable", "share", "rename", "references"])
    @pytest.mark.parametrize(
        "original",
        [
            pytest.param(b"{broken", id="malformed-json"),
            pytest.param(b'{"format_version": 999}', id="unsupported-version"),
            pytest.param(
                b'{"format_version":999,"disabled_packages":{"home":["deploy"]},"format_version":1}',
                id="duplicate-version",
            ),
            pytest.param(b'{"format_version":"\xff"}', id="invalid-encoding"),
            pytest.param(b"[" * 20000 + b"0" + b"]" * 20000, id="decoder-depth"),
        ],
    )
    def test_mutation_preserves_invalid_existing_policy(
        self, storage: StorageManager, operation: str, original: bytes
    ) -> None:
        path = write_policy(storage, original)
        service = SkillPolicyService(storage)

        assert service.load() == SkillPolicy()
        with pytest.raises(SkillPolicyError):
            if operation == "disable":
                service.set_package_disabled(DEPLOY, disabled=True)
            elif operation == "share":
                service.set_shared("main", "deploy", shared=True, receivers=["two"])
            elif operation == "rename":
                service.retarget_agent("main", "renamed")
            else:
                service.references_agent("renamed")
        assert path.read_bytes() == original

    def test_unavailable_policy_does_not_hide_agent_references(
        self, storage: StorageManager, monkeypatch: pytest.MonkeyPatch, deny_access
    ) -> None:
        path = write_policy(
            storage, {"format_version": 1, "shared": {"owner": {"deploy": ["two"]}}}
        )
        service = SkillPolicyService(storage)
        assert service.references_agent("two")
        deny_access(path)
        monkeypatch.setattr("core.utils.atomic._sleep", lambda _delay: None)

        assert service.load() == SkillPolicy()
        assert service.validation_diagnostics()
        with pytest.raises(SkillPolicyError):
            service.references_agent("two")
        with pytest.raises(SkillPolicyError):
            service.set_package_disabled(DEPLOY, disabled=True)

        monkeypatch.undo()
        assert service.references_agent("two")
        assert DEPLOY not in service.load().disabled_packages

    @pytest.mark.parametrize("name", ["bad name", "deploy\n", "x" * 65])
    def test_mutation_rejects_skill_names_that_cannot_round_trip(
        self, storage: StorageManager, name: str
    ) -> None:
        service = SkillPolicyService(storage)
        with pytest.raises(SkillPolicyError):
            service.set_package_disabled(SkillPackageRef("home", name), disabled=True)
        with pytest.raises(SkillPolicyError):
            service.set_shared("main", name, shared=True, receivers=["two"])
        assert not policy_path(storage).exists()

    @pytest.mark.parametrize(
        "ref",
        [
            SkillPackageRef("project", "deploy", "repo"),
            SkillPackageRef("home", "deploy", "elsewhere"),
            SkillPackageRef("extension", "deploy"),
            SkillPackageRef("agent", "deploy", "Not An Id"),
        ],
    )
    def test_disable_refuses_a_package_without_a_valid_source(
        self, storage: StorageManager, ref: SkillPackageRef
    ) -> None:
        # Project Skills are turned off in their Project, not here.
        with pytest.raises(SkillPolicyError):
            SkillPolicyService(storage).set_package_disabled(ref, disabled=True)
        assert not policy_path(storage).exists()

    @pytest.mark.parametrize("receivers", [[], ["bad name"], ["two\n"], ["main"]])
    def test_share_rejects_receivers_that_cannot_round_trip(
        self, storage: StorageManager, receivers: list[str]
    ) -> None:
        service = SkillPolicyService(storage)
        with pytest.raises(SkillPolicyError):
            service.set_shared("main", "deploy", shared=True, receivers=receivers)
        assert not policy_path(storage).exists()

    def test_disabled_packages_persist_by_source_and_toggle(self, storage: StorageManager) -> None:
        service = SkillPolicyService(storage)
        refs = {
            DEPLOY,
            SkillPackageRef("bundled", "deploy"),
            SkillPackageRef("extension", "computer-use", "computer-use"),
            SkillPackageRef("folder", "review", "~/team-skills"),
            SkillPackageRef("agent", "deploy", "main"),
        }

        for ref in refs:
            service.set_package_disabled(ref, disabled=True)

        # The same name stays apart per source.
        document = json.loads(policy_path(storage).read_text(encoding="utf-8"))
        assert document == {
            "format_version": POLICY_FORMAT_VERSION,
            "disabled_packages": {
                "home": ["deploy"],
                "bundled": ["deploy"],
                "extensions": {"computer-use": ["computer-use"]},
                "folders": {"~/team-skills": ["review"]},
                "agents": {"main": ["deploy"]},
            },
            "shared": {},
        }
        assert service.load().disabled_packages == refs

        service.set_package_disabled(DEPLOY, disabled=False)

        document = json.loads(policy_path(storage).read_text(encoding="utf-8"))
        assert document["disabled_packages"]["home"] == []
        assert service.load().disabled_packages == refs - {DEPLOY}

    def test_mutations_write_unknown_fields_and_unusable_entries_back_unchanged(
        self, storage: StorageManager
    ) -> None:
        path = write_policy(
            storage,
            {
                "format_version": POLICY_FORMAT_VERSION,
                "future": {"kept": True},
                "disabled_packages": {"home": ["bad name!", "old"], "future_source": ["x"]},
                "shared": {
                    "main": {"also bad!": ["two"], "notes": ["Not An Id", "two"]},
                    "other": {"deploy": []},
                },
            },
        )
        service = SkillPolicyService(storage)

        service.set_package_disabled(DEPLOY, disabled=True)
        service.set_package_disabled(SkillPackageRef("home", "old"), disabled=False)
        service.set_shared("main", "review", shared=True, receivers=["two"])
        service.retarget_agent("main", "renamed")
        service.retarget_agent("two", "receiver")

        document = json.loads(path.read_text(encoding="utf-8"))
        assert document["future"] == {"kept": True}
        assert document["disabled_packages"]["home"] == ["bad name!", "deploy"]
        assert document["disabled_packages"]["future_source"] == ["x"]
        assert document["shared"] == {}
        assert document["unconfirmed_shares"] == {
            "renamed": {
                "also bad!": ["receiver"],
                "notes": ["Not An Id", "receiver"],
                "review": ["receiver"],
            },
            "other": {"deploy": []},
        }
        # The effective policy still leaves the unusable entries out.
        assert service.load() == SkillPolicy(
            disabled_packages=frozenset({DEPLOY}),
            unconfirmed={
                "renamed": {"notes": frozenset({"receiver"}), "review": frozenset({"receiver"})}
            },
        )

    def test_agent_retarget_moves_every_reference_once_and_reverts(
        self, storage: StorageManager
    ) -> None:
        service = SkillPolicyService(storage)
        service.retarget_agent("main", "renamed")
        assert not policy_path(storage).exists()
        service.set_shared("main", "notes", shared=True, receivers=["two"])
        service.set_shared("two", "review", shared=True, receivers=["main"])
        service.set_package_disabled(SkillPackageRef("agent", "private", "main"), disabled=True)
        original = policy_path(storage).read_bytes()

        service.retarget_agent("main", "renamed")

        assert not service.references_agent("main")
        assert service.references_agent("renamed")
        assert service.load() == SkillPolicy(
            disabled_packages=frozenset({SkillPackageRef("agent", "private", "renamed")}),
            unconfirmed={
                "renamed": {"notes": frozenset({"two"})},
                "two": {"review": frozenset({"renamed"})},
            },
        )
        moved = policy_path(storage).read_bytes()
        service.retarget_agent("main", "renamed")
        assert policy_path(storage).read_bytes() == moved
        service.retarget_agent("renamed", "main")
        service.retarget_agent("renamed", "main")
        assert policy_path(storage).read_bytes() == original

    @pytest.mark.parametrize(
        "shared",
        [
            {"renamed": {}},
            {"renamed": {"bad name!": ["other"]}},
            {"other": {"bad name!": ["renamed"]}},
        ],
    )
    def test_agent_retarget_refuses_stored_target_references(
        self, storage: StorageManager, shared: dict[str, dict[str, list[str]]]
    ) -> None:
        path = write_policy(
            storage,
            {
                "format_version": POLICY_FORMAT_VERSION,
                "disabled_packages": {"agents": {"main": ["private"]}},
                "shared": shared,
            },
        )
        service = SkillPolicyService(storage)
        original = path.read_bytes()

        assert service.references_agent("renamed")
        with pytest.raises(SkillPolicyError):
            service.retarget_agent("main", "renamed")
        assert path.read_bytes() == original

    def test_sharing_groups_by_owner_beside_disabled_packages(
        self, storage: StorageManager
    ) -> None:
        service = SkillPolicyService(storage)

        service.set_shared("main", "notes", shared=True, receivers=["two"])
        service.set_shared("two", "deploy", shared=True, receivers=["main"])
        service.set_package_disabled(SkillPackageRef("bundled", "other"), disabled=True)

        policy = service.load()
        assert policy.disabled_packages == {SkillPackageRef("bundled", "other")}
        assert not policy.shared
        assert policy.unconfirmed == {
            "main": {"notes": frozenset({"two"})},
            "two": {"deploy": frozenset({"main"})},
        }

        service.set_shared("main", "notes", shared=False)

        # An owner without shared Skills is dropped.
        assert service.load().unconfirmed == {"two": {"deploy": frozenset({"main"})}}

    def test_merged_skill_moves_its_shares_to_the_skill_that_absorbed_it(
        self, storage: StorageManager
    ) -> None:
        service = SkillPolicyService(storage)
        service.set_shared("main", "deploy-web", shared=True, receivers=["two", "three"])
        service.set_shared("main", "deploy", shared=True, receivers=["two"])
        service.set_shared("two", "deploy-web", shared=True, receivers=["main"])

        moved = service.move_shared("main", "deploy-web", "deploy")

        # The absorbing Skill reaches every receiver of either Skill; another
        # owner's Skill of the same name keeps its shares.
        assert moved == service.load()
        assert service.load().unconfirmed == {
            "main": {"deploy": frozenset({"two", "three"})},
            "two": {"deploy-web": frozenset({"main"})},
        }
        # A Skill without shares moves nothing and writes nothing.
        before = policy_path(storage).read_bytes()
        assert service.move_shared("main", "notes", "deploy") is None
        assert policy_path(storage).read_bytes() == before

    def test_write_failure_raises_skill_policy_error(
        self, storage: StorageManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        service = SkillPolicyService(storage)

        def fail_write(*args: object, **kwargs: object) -> None:
            raise OSError("disk full")

        monkeypatch.setattr("core.json_documents.atomic_write_text", fail_write)

        with pytest.raises(SkillPolicyError):
            service.set_package_disabled(DEPLOY, disabled=True)

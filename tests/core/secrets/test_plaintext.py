"""Conversion of the plaintext credential files (.env, oauth/*.json) into the Secret Store."""

from __future__ import annotations

import logging
import sys
import traceback
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path
from typing import Literal

import pytest

from core.database import capture_config_backup, list_config_backups, write_bootstrap_marker
from core.database import config_backups as config_backups_module
from core.database._update_finalization import finalization_lock
from core.providers.accounts import Account
from core.providers.token_store import TokenStore
from core.secrets import (
    CREDENTIALS,
    OAUTH_TOKENS,
    PlaintextImport,
    SecretEntryUnavailableError,
    SecretStoreError,
    SecretStoreUnavailableError,
    credential_file_reports,
    ignored_plaintext_files,
    import_plaintext_credentials,
    retire_plaintext_credentials,
    secret_store_health,
    settle_plaintext_credentials,
)
from core.secrets.store import SecretTransaction, Section
from tests.core.secrets.secrets_test_support import TOKEN_TEXT, data_directory, open_store
from tests.directory_links import link_directory

TOKEN = "oauth/github-copilot-oauth.json"


def _data_dir(tmp_path: Path) -> Path:
    root = data_directory(tmp_path)
    write_bootstrap_marker(root)
    return root


def _write(data_dir: Path, relative: str, content: str | bytes) -> Path:
    path = data_dir.joinpath(*relative.split("/"))
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, str):
        content = content.encode("utf-8")
    path.write_bytes(content)
    return path


def _contents(*paths: Path) -> dict[Path, bytes | None]:
    return {path: path.read_bytes() if path.exists() else None for path in paths}


@pytest.mark.parametrize("remove_all_sources", [False, True])
def test_an_import_mirrors_the_plaintext_files_and_changes_none_of_them(
    tmp_path: Path, remove_all_sources: bool
) -> None:
    data_dir = _data_dir(tmp_path)
    env = _write(
        data_dir,
        ".env",
        "# provider keys\r\n"
        "OPENAI_API_KEY=sk-openai\r\n"
        'ANTHROPIC_API_KEY="sk-ant=with=equals"\r\n'
        "TEMPLATE_PLACEHOLDER=\r\n"
        "USER_REMOVED=test-value\n"
        "SPLIT_VALUE=one two\n"
        "OPENAI_API_KEY=sk-openai-later\n",
    )
    token = _write(data_dir, TOKEN, TOKEN_TEXT)
    files = _contents(env, token)
    store = open_store(tmp_path)

    imported = import_plaintext_credentials(store)

    assert imported == PlaintextImport(
        sources=(".env", TOKEN),
        credentials=("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "SPLIT_VALUE", "USER_REMOVED"),
        oauth_tokens=("github-copilot-oauth",),
    )
    assert store.entries(CREDENTIALS) == {
        "ANTHROPIC_API_KEY": "sk-ant=with=equals",
        "OPENAI_API_KEY": "sk-openai-later",
        "SPLIT_VALUE": "one two",
        "USER_REMOVED": "test-value",
    }
    # Import keeps the ciphertext even when the old id has two possible owners.
    assert store.entry(OAUTH_TOKENS, "github-copilot-oauth") == TOKEN_TEXT
    assert TokenStore(store).load(Account("github-copilot", "oauth")) is None
    assert store.status().import_pending
    # A rolled-back update leaves the previous version its files.
    assert _contents(env, token) == files

    written = store.path.read_bytes()
    assert import_plaintext_credentials(store) == imported
    assert store.path.read_bytes() == written

    # Recording a conflict must not make the next retry re-add a removed value.
    store.remove_entry(CREDENTIALS, "USER_REMOVED")
    for _attempt in range(2):
        retry = import_plaintext_credentials(open_store(tmp_path))
        assert retry is not None and retry.conflicts == ("USER_REMOVED",)
        assert store.entry(CREDENTIALS, "USER_REMOVED") is None

    # A temporarily unreadable encoding also preserves the last import.
    original = env.read_bytes()
    env.write_bytes(original + b"\xff")
    skipped = import_plaintext_credentials(open_store(tmp_path))
    assert skipped is not None and ".env" in skipped.skipped
    env.write_bytes(original)
    assert import_plaintext_credentials(open_store(tmp_path)) == retry
    assert store.entry(CREDENTIALS, "USER_REMOVED") is None

    # While the import is pending, the store follows the files, but only where it
    # still holds what the import put there: a value set since stays.
    store.set_entry(CREDENTIALS, "ANTHROPIC_API_KEY", "sk-ant-set-in-the-webui")
    env.write_text("OPENAI_API_KEY=sk-rotated\nANTHROPIC_API_KEY=sk-ant-stale\n", encoding="utf-8")
    token.unlink()
    if remove_all_sources:
        env.unlink()
        # Explicit conversion never removes values, even with no remaining files.
        assert import_plaintext_credentials(open_store(tmp_path), remove_missing=False) is None
        assert store.entry(CREDENTIALS, "OPENAI_API_KEY") == "sk-openai-later"
    mirrored = import_plaintext_credentials(open_store(tmp_path))

    assert mirrored is not None
    assert mirrored.removed == (
        *(("OPENAI_API_KEY",) if remove_all_sources else ()),
        "SPLIT_VALUE",
        "oauth/github-copilot-oauth",
    )
    assert mirrored.conflicts == (() if remove_all_sources else ("ANTHROPIC_API_KEY",))
    assert store.entries(CREDENTIALS) == {
        "ANTHROPIC_API_KEY": "sk-ant-set-in-the-webui",
        **({} if remove_all_sources else {"OPENAI_API_KEY": "sk-rotated"}),
    }
    assert store.entries(OAUTH_TOKENS) == {}
    if remove_all_sources:
        record = store.import_record()
        assert record is not None and record["sources"] == {} and record["backups_pending"]

    # `convert` imports without removing anything, and never over a newer value.
    env.write_text("ANTHROPIC_API_KEY=sk-ant-stale\n", encoding="utf-8")
    converted = import_plaintext_credentials(open_store(tmp_path), remove_missing=False)

    assert converted is not None
    assert (converted.removed, converted.conflicts) == ((), ("ANTHROPIC_API_KEY",))
    assert store.entries(CREDENTIALS) == {
        "ANTHROPIC_API_KEY": "sk-ant-set-in-the-webui",
        **({} if remove_all_sources else {"OPENAI_API_KEY": "sk-rotated"}),
    }


@pytest.mark.parametrize(
    ("relative", "content", "skipped", "recorded"),
    [
        (
            ".env",
            # The store would hold names such as MY-KEY, but nothing could remove them.
            "OPENAI_API_KEY=sk-openai\nexport SHELL_STYLE=value\nc2VjcmV0/dG9rZW4=\n"
            "MY-KEY=value\n1KEY=value\n",
            {
                ".env:2": "not a credential name",
                ".env:3": "not a credential name",
                ".env:4": "not a credential name",
                ".env:5": "not a credential name",
            },
            True,
        ),
        (".env", b"OPENAI_API_KEY=sk-\xff\n", {".env": "not valid UTF-8"}, False),
        (TOKEN, '{"format_version": 1', {TOKEN: "not valid JSON"}, False),
        ("oauth/legacy.json", '{"access_token": "x"}', None, False),
    ],
    ids=["invalid names", "not UTF-8", "token not JSON", "token before Generation 1"],
)
def test_a_file_with_entries_that_cannot_be_imported_stays_and_is_reported(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    relative: str,
    content: str | bytes,
    skipped: dict[str, str] | None,
    recorded: bool,
) -> None:
    data_dir = _data_dir(tmp_path)
    path = _write(data_dir, relative, content)
    store = open_store(tmp_path)

    imported = import_plaintext_credentials(store)
    retired = retire_plaintext_credentials(store)

    assert imported is not None
    assert imported.sources == ((relative,) if recorded else ())
    if skipped is not None:
        assert dict(imported.skipped) == skipped
    else:
        assert imported.skipped[relative].startswith("does not load as an OAuth token")
    if recorded:
        assert retired is not None and retired.deleted == ()
    else:
        assert retired is None
    assert _contents(path) == {path: content if isinstance(content, bytes) else content.encode()}
    assert ignored_plaintext_files(store) == (relative,)
    assert store.import_record() is None
    # The status names the lines and how to resolve them, never their text: a line
    # that is no assignment may be a pasted secret.
    reason = str(secret_store_health(store)["degraded_reason"])
    assert relative in reason and "fix or remove what cannot be imported" in reason
    if recorded:
        assert "line 2: not a credential name" in reason
        assert "line 3: not a credential name" in reason
    for text in ("SHELL_STYLE", "c2VjcmV0", "sk-"):
        assert text not in reason and text not in caplog.text


@pytest.mark.parametrize("previous_import", ["none", "credentials", "template"])
def test_a_template_without_credentials_is_neither_imported_nor_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, previous_import: str
) -> None:
    data_dir = _data_dir(tmp_path)
    template = "# provider keys\nOPENAI_API_KEY=\n"
    env = _write(data_dir, ".env", template)
    store = open_store(tmp_path)
    if previous_import == "credentials":
        env.write_text("OPENAI_API_KEY=sk-openai\n", encoding="utf-8")
        import_plaintext_credentials(store)
        with monkeypatch.context() as older:
            older.setattr(
                config_backups_module,
                "CONFIGURATION_FILE_PATTERNS",
                (*config_backups_module.CONFIGURATION_FILE_PATTERNS, ".env"),
            )
            assert capture_config_backup(data_dir, reason="older") is not None
        env.write_text(template, encoding="utf-8")
    elif previous_import == "template":
        # A record written by an earlier version must not authorize deletion
        # of a file with no credentials either.
        store.update(
            lambda transaction: transaction.set_import_record(
                {
                    "sources": {
                        ".env": {
                            "fingerprint": transaction.fingerprint(env.read_bytes()),
                            "entries": {},
                        }
                    }
                }
            )
        )
        retired = retire_plaintext_credentials(store)
        assert retired is not None and retired.deleted == ()

    imported = import_plaintext_credentials(store)

    assert imported is not None and imported.sources == () and imported.credentials == ()
    assert imported.removed == (("OPENAI_API_KEY",) if previous_import == "credentials" else ())
    settle_plaintext_credentials(open_store(tmp_path), mode="normal")
    assert env.read_text(encoding="utf-8") == template
    assert store.import_record() is None
    assert store.entries(CREDENTIALS) == {}
    assert all(".env" not in backup.files for backup in list_config_backups(data_dir))
    if previous_import == "none":
        assert store.status().state == "absent"
    assert ignored_plaintext_files(store) == (".env",)


@pytest.mark.parametrize(
    "private_tree",
    [
        None,
        "update-checkpoints/.20250101T000000Z-0a1b2c3d.finalized",
        "snapshots/.20250101T000000Z-0a1b2c3d.finalizing",
    ],
)
def test_retiring_deletes_only_unchanged_imported_files_and_their_backup_copies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, private_tree: str | None
) -> None:
    data_dir = _data_dir(tmp_path)
    env = _write(data_dir, ".env", "OPENAI_API_KEY=sk-openai\n")
    token = _write(data_dir, TOKEN, TOKEN_TEXT)
    changed = _write(data_dir, "oauth/openai-codex.json", TOKEN_TEXT)
    # A backup an older vBot took, when the plaintext files were configuration files.
    with monkeypatch.context() as older:
        older.setattr(
            config_backups_module,
            "CONFIGURATION_FILE_PATTERNS",
            (*config_backups_module.CONFIGURATION_FILE_PATTERNS, ".env", "oauth/*.json"),
        )
        assert capture_config_backup(data_dir, reason="older") is not None
    published = _write(
        data_dir / "snapshots/20250101T000000Z-0a1b2c3d/documents", TOKEN, TOKEN_TEXT
    )
    private = (
        None
        if private_tree is None
        else _write(data_dir / private_tree / "documents", TOKEN, TOKEN_TEXT)
    )
    # Token files an older vBot's snapshot restore moved to quarantine: a copy of
    # what the store holds goes, another login stays and is reported.
    batch = data_dir / "quarantine" / "json-documents" / "20250101T000000-0a1b2c3d"
    _write(batch, TOKEN, TOKEN_TEXT)
    _write(batch, "oauth/older-login.json", TOKEN_TEXT.replace("token-value", "older"))
    store = open_store(tmp_path)
    import_plaintext_credentials(store)
    changed.write_text(TOKEN_TEXT.replace("token-value", "edited"), encoding="utf-8")

    with finalization_lock(data_dir) if private is not None else nullcontext():
        retired = retire_plaintext_credentials(store)

    assert retired is not None
    assert retired.deleted == (".env", TOKEN)
    assert dict(retired.kept) == {"oauth/openai-codex.json": "changed after the import"}
    assert (retired.backup_entries, retired.backups_complete) == (3, private is None)
    assert retired.incomplete_purge_sources == (("data_snapshots",) if private else ())
    assert retired.quarantine_copies == 1
    assert not published.exists()
    assert not env.exists() and not token.exists() and changed.exists()
    assert all(not backup.files for backup in list_config_backups(data_dir))
    assert store.entries(CREDENTIALS) == {"OPENAI_API_KEY": "sk-openai"}
    assert sorted(store.entries(OAUTH_TOKENS)) == ["github-copilot-oauth", "openai-codex"]
    if private is not None:
        assert private.is_file()
        assert (store.import_record() or {}).get("backups_pending") is True
        retried = retire_plaintext_credentials(store)
        assert retried is not None and retried.backups_complete and retried.snapshot_copies == 1
        assert not private.exists()
    assert store.import_record() is None
    assert ignored_plaintext_files(store) == ("oauth/openai-codex.json",)
    assert retire_plaintext_credentials(store) is None
    health = secret_store_health(store)
    assert health["plaintext_copies"] == [
        "quarantine/json-documents/20250101T000000-0a1b2c3d/oauth/older-login.json"
    ]
    assert "document quarantine" in str(health["degraded_reason"])
    assert "which keeps its values: oauth/openai-codex" in str(health["degraded_reason"])
    warned = {report.file_path for report in credential_file_reports(data_dir)}
    assert warned == {changed, batch / "oauth" / "older-login.json"}


@pytest.mark.parametrize(
    ("interruption", "before_retry"),
    [
        ("a file cannot be deleted", "nothing"),
        ("the process dies before the first deletion", "nothing"),
        ("the process dies", "nothing"),
        ("the process dies", "another import"),
        ("the process dies", "file changed"),
        ("the process dies", "directory linked"),
        ("the process dies", "stored value changed"),
    ],
)
def test_a_partial_or_interrupted_retire_retries_without_losing_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interruption: str, before_retry: str
) -> None:
    data_dir = _data_dir(tmp_path)
    env = _write(data_dir, ".env", "OPENAI_API_KEY=sk-openai\nBRAVE_API_KEY=brave\n")
    token = _write(data_dir, TOKEN, TOKEN_TEXT)
    store = open_store(tmp_path)
    settle_plaintext_credentials(store, mode="verification")

    class _Died(BaseException):
        pass

    unlink = Path.unlink
    first_deletion = interruption == "the process dies before the first deletion"

    def failing_unlink(path: Path, missing_ok: bool = False) -> None:
        if path == (env if first_deletion else token):
            if interruption.startswith("the process dies"):
                raise _Died
            raise PermissionError(13, "Access is denied", str(path))
        unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", failing_unlink)
    if interruption.startswith("the process dies"):
        with pytest.raises(_Died):
            retire_plaintext_credentials(store)
    else:
        retired = retire_plaintext_credentials(store)
        assert retired is not None and retired.deleted == (".env",)
        assert retired.kept[TOKEN].startswith("cannot be deleted")
    monkeypatch.undo()

    # Mirroring no longer owns these values, but a restart still knows which
    # files await deletion, even when the process died before the first unlink.
    assert env.exists() == first_deletion and token.exists()
    record = store.import_record()
    assert record is not None and record["sources"] == {}
    assert TOKEN in record["retiring_sources"]
    assert store.status().import_pending
    assert ignored_plaintext_files(store) == ()
    expected_token = TOKEN_TEXT
    if before_retry == "another import":
        # An explicit import preserves retirement metadata without restoring
        # missing-source deletion authority, even when the file later disappears.
        settle_plaintext_credentials(open_store(tmp_path), mode="verification")
        mirrored = import_plaintext_credentials(open_store(tmp_path))
        assert mirrored is not None and mirrored.removed == () and mirrored.sources == ()
        assert store.import_record() == record
        token.unlink()
        assert import_plaintext_credentials(open_store(tmp_path)) is None
    elif before_retry == "file changed":
        token.write_text(TOKEN_TEXT.replace("token-value", "edited"), encoding="utf-8")
    elif before_retry == "directory linked":
        shared = tmp_path / "shared"
        token.parent.replace(shared)
        link_directory(token.parent, shared)
    elif before_retry == "stored value changed":
        expected_token = TOKEN_TEXT.replace("token-value", "rotated")
        store.set_entry(OAUTH_TOKENS, "github-copilot-oauth", expected_token)

    settle_plaintext_credentials(open_store(tmp_path), mode="normal")

    assert store.entries(CREDENTIALS) == {"BRAVE_API_KEY": "brave", "OPENAI_API_KEY": "sk-openai"}
    assert store.entries(OAUTH_TOKENS) == {"github-copilot-oauth": expected_token}
    assert not env.exists()
    assert store.import_record() is None
    if before_retry in {"file changed", "directory linked", "stored value changed"}:
        assert token.exists()
        assert ignored_plaintext_files(store) == (TOKEN,)
        if before_retry == "directory linked":
            assert (tmp_path / "shared" / token.name).read_text(encoding="utf-8") == TOKEN_TEXT
    else:
        assert not token.exists()


@pytest.mark.parametrize("before_journal", [True, False])
def test_retirement_keeps_a_concurrent_import_for_the_next_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, before_journal: bool
) -> None:
    data_dir = _data_dir(tmp_path)
    env = _write(data_dir, ".env", "EXAMPLE=test-value\n")
    store = open_store(tmp_path)
    import_plaintext_credentials(store)
    update = store.update
    token = data_dir / TOKEN

    def import_another_file() -> None:
        _write(data_dir, TOKEN, TOKEN_TEXT)
        import_plaintext_credentials(open_store(tmp_path))

    def interleave[Result](change: Callable[[SecretTransaction], Result]) -> Result:
        monkeypatch.setattr(store, "update", update)
        if before_journal:
            import_another_file()
        result = update(change)
        if not before_journal:
            import_another_file()
        return result

    monkeypatch.setattr(store, "update", interleave)
    with pytest.raises(SecretStoreError):
        retire_plaintext_credentials(store)
    assert token.exists() and store.status().import_pending
    settle_plaintext_credentials(open_store(tmp_path), mode="normal")
    assert not token.exists() and not env.exists()
    assert store.import_record() is None
    assert store.entries(CREDENTIALS) == {"EXAMPLE": "test-value"}
    assert store.entries(OAUTH_TOKENS) == {"github-copilot-oauth": TOKEN_TEXT}


@pytest.mark.parametrize(
    "change_during_journal", ["source edited", "directory linked", "value rotated"]
)
def test_retire_checks_the_source_and_store_after_persisting_the_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change_during_journal: str
) -> None:
    data_dir = _data_dir(tmp_path)
    token = _write(data_dir, TOKEN, TOKEN_TEXT)
    store = open_store(tmp_path)
    import_plaintext_credentials(store)
    expected_file = TOKEN_TEXT
    expected_value = TOKEN_TEXT
    update = store.update
    changed = False

    def commit_and_change[Result](change: Callable[[SecretTransaction], Result]) -> Result:
        nonlocal changed, expected_file, expected_value
        result = update(change)
        if changed:
            return result
        changed = True
        record = store.import_record()
        assert record is not None and TOKEN in record["retiring_sources"]
        if change_during_journal == "source edited":
            expected_file = TOKEN_TEXT.replace("token-value", "edited")
            token.write_text(expected_file, encoding="utf-8")
        elif change_during_journal == "directory linked":
            shared = tmp_path / "shared"
            token.parent.replace(shared)
            link_directory(token.parent, shared)
        else:
            expected_value = TOKEN_TEXT.replace("token-value", "rotated")
            open_store(tmp_path).set_entry(OAUTH_TOKENS, "github-copilot-oauth", expected_value)
        return result

    monkeypatch.setattr(store, "update", commit_and_change)
    result = retire_plaintext_credentials(store)

    assert result is not None and result.deleted == () and TOKEN in result.kept
    assert token.read_text(encoding="utf-8") == expected_file
    assert store.entries(OAUTH_TOKENS) == {"github-copilot-oauth": expected_value}
    assert store.import_record() is None
    assert ignored_plaintext_files(store) == (TOKEN,)


def test_a_linked_plaintext_file_is_imported_but_never_deleted(tmp_path: Path) -> None:
    data_dir = _data_dir(tmp_path)
    shared = tmp_path / "shared"
    shared_token = _write(shared, "github-copilot-oauth.json", TOKEN_TEXT)
    link_directory(data_dir / "oauth", shared)
    shared_env = _write(tmp_path, "shared.env", "OPENAI_API_KEY=sk-openai\n")
    env_linked = True
    try:
        (data_dir / ".env").symlink_to(shared_env)
    except OSError:
        env_linked = False
    store = open_store(tmp_path)

    settle_plaintext_credentials(store, mode="verification")
    settle_plaintext_credentials(open_store(tmp_path), mode="normal")

    assert sorted(store.entries(OAUTH_TOKENS)) == ["github-copilot-oauth"]
    assert shared_token.read_text(encoding="utf-8") == TOKEN_TEXT
    assert (data_dir / TOKEN).exists()
    expected = [TOKEN]
    if env_linked:
        assert store.entries(CREDENTIALS) == {"OPENAI_API_KEY": "sk-openai"}
        assert (data_dir / ".env").is_symlink() and shared_env.exists()
        expected.insert(0, ".env")
    health = secret_store_health(store)
    assert health["plaintext_files"] == expected
    reason = str(health["degraded_reason"])
    assert "lies in the oauth directory, which is a link" in reason
    assert "its credentials are in the Secret Store" in reason
    reports = credential_file_reports(data_dir)
    assert len(reports) == len(expected)
    assert all("vBot never deletes it" in report.diagnostics[0].message for report in reports)


@pytest.mark.skipif(sys.platform != "win32", reason="names ignore case on Windows only")
def test_on_windows_an_imported_name_takes_the_spelling_of_the_environment(
    tmp_path: Path,
) -> None:
    data_dir = _data_dir(tmp_path)
    _write(data_dir, ".env", "openai_api_key=sk-lower\nOpenAI_Api_Key=sk-later\n")
    store = open_store(tmp_path)

    imported = import_plaintext_credentials(store)

    assert imported is not None and imported.credentials == ("OPENAI_API_KEY",)
    assert store.entries(CREDENTIALS) == {"OPENAI_API_KEY": "sk-later"}


def test_an_update_imports_while_it_verifies_and_deletes_once_it_is_committed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="vbot")
    data_dir = _data_dir(tmp_path)
    settle_plaintext_credentials(open_store(tmp_path), mode="verification")
    assert not (data_dir / "secrets.json").exists()
    env = _write(data_dir, ".env", "OPENAI_API_KEY=sk-openai\n")
    token = _write(data_dir, "oauth/github-copilot-oauth--private_account.json", TOKEN_TEXT)
    files = _contents(env, token)

    # The new version's verification start, then a rollback and a second attempt.
    for _attempt in range(2):
        settle_plaintext_credentials(open_store(tmp_path), mode="verification")
        assert _contents(env, token) == files
    # The first normal start once the new version is active.
    settle_plaintext_credentials(open_store(tmp_path), mode="normal")

    assert _contents(env, token) == {env: None, token: None}
    assert not (data_dir / "oauth").exists()
    assert "private_account" not in caplog.text
    store = open_store(tmp_path)
    assert store.entries(CREDENTIALS) == {"OPENAI_API_KEY": "sk-openai"}
    assert store.import_record() is None

    # A plaintext file that appears later is ignored and never read, in every mode.
    later = _write(data_dir, ".env", "OPENAI_API_KEY=sk-later\n")
    caplog.clear()
    modes: tuple[Literal["verification", "normal", "test"], ...] = (
        "verification",
        "normal",
        "test",
    )
    for mode in modes:
        settle_plaintext_credentials(open_store(tmp_path), mode=mode)

    assert later.read_text(encoding="utf-8") == "OPENAI_API_KEY=sk-later\n"
    assert open_store(tmp_path).entries(CREDENTIALS) == {"OPENAI_API_KEY": "sk-openai"}
    warnings = [
        record.getMessage() for record in caplog.records if record.levelno == logging.WARNING
    ]
    assert len(warnings) == 3
    assert all("files=.env" in message for message in warnings)
    assert "sk-later" not in caplog.text


@pytest.mark.parametrize(
    ("failure", "error_type"),
    [
        ("mismatch", SecretStoreError),
        ("damaged", SecretEntryUnavailableError),
        ("unreadable", PermissionError),
        ("unreadable record", SecretStoreUnavailableError),
    ],
)
def test_verification_fails_without_exposing_provider_accounts_in_the_startup_traceback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deny_access: Callable[[Path], None],
    caplog: pytest.LogCaptureFixture,
    failure: str,
    error_type: type[Exception],
) -> None:
    data_dir = _data_dir(tmp_path)
    token = _write(data_dir, "oauth/github-copilot-oauth--private_account.json", TOKEN_TEXT)
    store = open_store(tmp_path)

    def failed_readback(section: str, name: str) -> None:
        assert (section, name) == (OAUTH_TOKENS, token.stem)
        if failure == "damaged":
            raise SecretEntryUnavailableError(name) from ValueError(str(token))

    if failure == "unreadable":
        deny_access(token)
    elif failure == "unreadable record":
        settle_plaintext_credentials(store, mode="verification")
        monkeypatch.setattr("core.secrets.store._sleep", lambda delay: None)
        deny_access(store.path)
    else:
        monkeypatch.setattr(store, "entry", failed_readback)

    with pytest.raises(error_type) as caught:
        settle_plaintext_credentials(store, mode="verification")

    # Runtime logs the traceback, including any unsuppressed exception chain.
    assert "private_account" not in "".join(traceback.format_exception(caught.value))
    assert "private_account" not in caplog.text
    if failure == "unreadable":
        [report] = credential_file_reports(data_dir)
        assert report.file_path == token
    monkeypatch.undo()
    assert token.read_text(encoding="utf-8") == TOKEN_TEXT


@pytest.mark.parametrize("checking_copy", [False, True], ids=["source", "quarantine"])
def test_retirement_retries_failed_store_comparisons(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deny_access: Callable[[Path], None],
    checking_copy: bool,
) -> None:
    data_dir = _data_dir(tmp_path)
    env = _write(data_dir, ".env", "OPENAI_API_KEY=sk-openai\n")
    batch = data_dir / "quarantine" / "json-documents" / "20250101T000000-0a1b2c3d"
    copy = _write(batch, ".env", env.read_bytes())
    store = open_store(tmp_path)
    settle_plaintext_credentials(store, mode="verification")
    # Even a read failure confined to the comparison with the source
    # must keep the file recorded for retry.
    entries = store.entries

    def unreadable(section: Section, **options: bool) -> dict[str, str]:
        if checking_copy and env.exists():
            return entries(section, **options)
        deny_access(store.path)
        try:
            return entries(section, **options)
        finally:
            monkeypatch.undo()

    monkeypatch.setattr("core.secrets.store._sleep", lambda delay: None)
    monkeypatch.setattr(store, "entries", unreadable)
    if checking_copy:
        retired = retire_plaintext_credentials(store)
        assert retired is not None and retired.deleted == (".env",)
        assert retired.incomplete_purge_sources == ("document_quarantine",)
        assert not retired.backups_complete and not env.exists()
        assert (store.import_record() or {}).get("backups_pending") is True
    else:
        with pytest.raises(SecretStoreUnavailableError):
            retire_plaintext_credentials(store)
        assert env.exists() and store.status().import_pending
    assert copy.exists()
    settle_plaintext_credentials(open_store(tmp_path), mode="normal")
    assert not env.exists() and not copy.exists()
    assert store.import_record() is None
    assert store.entries(CREDENTIALS) == {"OPENAI_API_KEY": "sk-openai"}


def test_an_unopenable_store_keeps_every_plaintext_file(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    data_dir = _data_dir(tmp_path)
    env = _write(data_dir, ".env", "OPENAI_API_KEY=sk-openai\n")
    store = open_store(tmp_path)
    settle_plaintext_credentials(store, mode="verification")
    Path(str(store.status().key_location)).unlink()
    files = _contents(env, store.path)

    unavailable = open_store(tmp_path)
    with pytest.raises(SecretStoreUnavailableError):
        import_plaintext_credentials(unavailable)
    with pytest.raises(SecretStoreUnavailableError):
        settle_plaintext_credentials(unavailable, mode="verification")
    settle_plaintext_credentials(unavailable, mode="normal")

    assert _contents(env, store.path) == files
    assert "were not removed; the next start tries again" in caplog.text
    health = secret_store_health(unavailable)
    assert health["state"] == "unavailable"
    assert health["plaintext_files"] == []
    assert "the Secret Store is unavailable" in str(health["degraded_reason"])


def test_a_store_in_quarantine_is_reported_while_secrets_json_is_missing(tmp_path: Path) -> None:
    data_dir = _data_dir(tmp_path)
    store = open_store(tmp_path)
    store.set_entry(CREDENTIALS, "OPENAI_API_KEY", "sk-openai")
    # Where the document-set restore of an older vBot moved it.
    batch = data_dir / "quarantine" / "json-documents" / "20260101T000000-0a1b2c3d"
    batch.mkdir(parents=True)
    store.path.replace(batch / "secrets.json")

    health = secret_store_health(open_store(tmp_path))
    assert health["state"] == "absent"
    assert health["quarantined_stores"] == [
        "quarantine/json-documents/20260101T000000-0a1b2c3d/secrets.json"
    ]
    assert "move it back to <data-dir>/secrets.json" in str(health["degraded_reason"])
    [report] = credential_file_reports(data_dir)
    assert report.file_path == store.path
    assert "a Secret Store lies in quarantine" in report.diagnostics[0].message

    (batch / "secrets.json").replace(store.path)
    restored = open_store(tmp_path)
    assert restored.entries(CREDENTIALS) == {"OPENAI_API_KEY": "sk-openai"}
    assert secret_store_health(restored)["degraded_reason"] is None
    assert credential_file_reports(data_dir) == []

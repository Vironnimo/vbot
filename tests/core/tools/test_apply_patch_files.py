"""apply_patch file effects: formats, read guard, paths and links, stamps, locks and failures."""

from __future__ import annotations

import asyncio
import errno
import os
import runpy
import stat
import sys
import threading
import warnings
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from core.permissions import PermissionDenied
from core.sessions import ChatSession, ChatSessionManager, SessionAddress
from core.tools import ToolContext
from core.tools import _file_changes as file_changes_module
from core.tools import file_state as file_state_module
from core.tools._patch_report import edit_outcome
from core.tools.change_tracker import ChangeTracker
from core.tools.file_state import FileReadState
from tests.core.permissions.command_check_support import restricted
from tests.core.tools.apply_patch_test_support import apply, call, context, registry, text, update
from tests.core.tools.file_state_test_support import held_by_another_program

BOM = b"\xef\xbb\xbf"


@pytest.mark.asyncio
async def test_patch_hard_denial_precedes_any_approval_or_change(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    outside = tmp_path / "outside.txt"
    forbidden = work / "forbidden.txt"
    boundary = restricted(work, deny=["Edit({workdir}/forbidden.txt)"])
    requests: list[Any] = []

    async def approve(
        _context: Any, _reason: str, requirements: Any, _arguments: Any, _cwd: Any
    ) -> bool:
        requests.append(requirements)
        return True

    async def refresh(_force: bool) -> tuple[Any, dict[str, Any]]:
        return boundary, {"computer_id": "server", "allowed_computer_ids": ["server"]}

    ctx = context(work, permissions=boundary, approval_hook=approve, approval_refresh_hook=refresh)
    patch = (
        f"*** Begin Patch\n*** Add File: {outside}\n+outside\n"
        f"*** Add File: {forbidden}\n+forbidden\n*** End Patch"
    )
    with pytest.raises(PermissionDenied):
        await registry().dispatch(ctx, {"patch": patch})
    assert requests == [] and not outside.exists() and not forbidden.exists()


@pytest.mark.parametrize(
    ("ending", "bom", "final"),
    [
        (b"\n", b"", True),
        (b"\n", BOM, False),
        (b"\r\n", b"", False),
        (b"\r\n", BOM, True),
        (b"\r", b"", True),
        (b"\r", BOM, False),
    ],
)
def test_update_and_replacement_preserve_encoding_endings_and_permissions(
    tmp_path, ending, bom, final
):
    path = tmp_path / "file.txt"
    before = ending.join([b"unchanged\t  ", b"old = 1", b"tail"])
    path.write_bytes(bom + before + (ending if final else b""))
    mode = stat.S_IMODE(path.stat().st_mode)
    state = FileReadState()

    updated = apply(tmp_path, update("@@\n unchanged\t  \n-old = 1\n+new = 2\n tail"), state=state)

    assert updated["ok"], updated
    assert path.read_bytes() == bom + before.replace(b"old = 1", b"new = 2") + (
        ending if final else b""
    )
    patch = "*** Delete File: file.txt\n*** Add File: file.txt\n+new\n+content"
    if not final:
        patch += "\n\\ No newline at end of file"
    replaced = apply(tmp_path, patch, state=state)
    assert text(replaced) == "Replaced the content of file.txt (2 lines)."
    assert path.read_bytes() == bom + b"new" + ending + b"content" + (ending if final else b"")
    assert stat.S_IMODE(path.stat().st_mode) == mode
    assert state.check_stale("session-test", path) is None
    assert text(apply(tmp_path, patch, state=state)) == (
        "file.txt already has this content. No file was changed."
    )


def test_add_and_append_use_lf_when_a_file_has_only_unicode_separators(tmp_path):
    path = tmp_path / "one-line.json"
    path.write_bytes('{"k":"x y"}'.encode())
    state = FileReadState()
    state.record_read("session-test", path.resolve())

    assert apply(tmp_path, update("@@\n+more", "one-line.json"), state=state)["ok"]
    assert path.read_bytes() == '{"k":"x y"}\nmore\n'.encode()
    assert apply(tmp_path, "*** Add File: one-line.json\n+{\n+}", state=state)["ok"]
    assert path.read_bytes() == b"{\n}\n"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("read_session", "arguments", "ending"),
    [
        (None, {"file_path": "file.txt", "content": "new\n"}, b"\r\n"),
        (None, {"patch": "*** Delete File: file.txt\n*** Add File: ./file.txt\n+new"}, b"\r\n"),
        # A recovered Add body without + still needs this Session's read.
        ("another-session", {"patch": "*** Add File: file.txt\nnew"}, b"\r"),
        ("session-test", {"patch": "*** Add File: file.txt\n+new"}, b"\n"),
    ],
)
async def test_full_replacement_needs_a_current_read_by_this_session(
    tmp_path, read_session, arguments, ending, monkeypatch
):
    path = tmp_path / "file.txt"
    path.write_bytes(b"one" + ending + b"two" + ending)
    state = FileReadState()
    tools = registry(state)
    code = "file_not_read"
    if read_session:
        state.record_read(read_session, path)
    if read_session == "session-test":
        path.write_bytes(b"one\ntwo\nthree\n")
        # A failed follow-up stat cannot override the planning snapshot.
        monkeypatch.setattr(file_state_module, "_stamp", lambda _: None)
        code = "file_modified_since_read"
    before = path.read_bytes()

    refused = await call(tmp_path, arguments, tools=tools)

    assert refused["error"]["code"] == code
    message = text(refused)
    # The error shows the whole small file, which counts as the read the guard asks for.
    assert "Its current content follows and now counts as read" in message
    assert "\n1| one\n2| two\n" in f"{message}\n" and "\r" not in message
    assert message.startswith("No file was changed.\n")
    assert path.read_bytes() == before
    replaced = await call(tmp_path, arguments, tools=tools)
    assert text(replaced) == "Replaced the content of file.txt (1 line)."
    assert path.read_bytes() == b"new" + ending


@pytest.mark.asyncio
@pytest.mark.usefixtures("current_format_data_directory")
async def test_full_replacement_read_authority_follows_the_canonical_session_generation(
    tmp_path: Path,
) -> None:
    sessions = ChatSessionManager(tmp_path)
    try:
        owner = sessions.create("alice", session_id="main")
        other_agent = sessions.create("bob", session_id="main")
        other_project = sessions.create("alice", session_id="main", project_id="project")
        path = tmp_path / "shared.txt"
        tools = registry(read=True)

        def caller(session: ChatSession, tool: str) -> ToolContext:
            return replace(
                context(tmp_path),
                agent_id=session.address.agent_id,
                session_id=session.id,
                project_id=session.address.project_id,
                session_generation_id=session.generation_id,
                tool_name=tool,
            )

        path.write_text("original", encoding="utf-8")
        assert (await tools.dispatch(caller(owner, "read"), {"path": "shared.txt"}))["ok"]
        for foreign in (other_agent, other_project):
            denied = await tools.dispatch(
                caller(foreign, "write"), {"path": "shared.txt", "content": "changed"}
            )
            assert denied["error"]["code"] == "file_not_read"
            assert path.read_text() == "original"
        missing_generation = replace(caller(owner, "write"), session_generation_id=None)
        anonymous = await tools.dispatch(
            missing_generation, {"path": "shared.txt", "content": "changed"}
        )
        assert anonymous["error"]["code"] == "file_not_read"
        assert "\n1| original" in text(anonymous)
        # Repeating the call cannot establish read authority without a generation.
        assert (
            await tools.dispatch(missing_generation, {"path": "shared.txt", "content": "changed"})
        )["error"]["code"] == "file_not_read"
        moved = await sessions.move(owner.address, SessionAddress(None, "alice", "moved"))
        moved = sessions.get(moved.address)
        assert moved.generation_id == owner.generation_id
        assert (
            await tools.dispatch(caller(moved, "write"), {"path": "shared.txt", "content": "moved"})
        )["ok"]
        sessions.delete(moved.address)
        recreated = sessions.create("alice", session_id="moved")
        assert recreated.generation_id != moved.generation_id
        assert (
            await tools.dispatch(
                caller(recreated, "write"), {"path": "shared.txt", "content": "replacement"}
            )
        )["error"]["code"] == "file_not_read"
        assert path.read_text() == "moved"
    finally:
        sessions.close()


@pytest.mark.parametrize("payload", [b"line\n" * 401, b"\xff\x00\x01 binary"])
def test_overwrite_guard_names_read_for_large_or_binary_files(tmp_path, payload):
    path = tmp_path / "file.txt"
    path.write_bytes(payload)
    state = FileReadState()
    result = apply(tmp_path, "*** Add File: file.txt\n+new", state=state)
    assert result["error"]["code"] == "file_not_read"
    assert 'read(path="file.txt")' in text(result)
    assert state.check_stale("session-test", path) is not None
    assert path.read_bytes() == payload
    without_read = context(tmp_path, offered_tools=("apply_patch",))
    denied = apply(tmp_path, "*** Add File: file.txt\n+new", state=state, ctx=without_read)
    assert denied["error"]["code"] == "file_not_read"
    assert "read(path=" not in text(denied)
    assert "targeted change" in text(denied)


def test_partial_overwrite_retry_keeps_prior_additions_once(tmp_path):
    state = FileReadState()
    (tmp_path / "a.txt").write_bytes(b"start\n")
    (tmp_path / "b.txt").write_bytes(b"present\n")
    replacement = "*** Add File: b.txt\n+replacement"
    patch = (
        "*** Update File: a.txt\n@@\n+appended\n"
        "*** Add File: a.txt\n+start\n+appended\n" + replacement
    )
    result = apply(tmp_path, patch, state=state)
    assert edit_outcome(text(result)) == "partial"
    assert "1 of 3 changes applied; 1 did not; 1 already satisfied" in text(result)
    assert "resend only the replacement for b.txt" in text(result)
    assert "send the same call" not in text(result)
    assert apply(tmp_path, replacement, state=state)["ok"]
    assert (tmp_path / "a.txt").read_bytes() == b"start\nappended\n"
    assert (tmp_path / "b.txt").read_bytes() == b"replacement\n"


@pytest.mark.asyncio
async def test_overwrite_guard_does_not_stamp_unseen_content(tmp_path, monkeypatch):
    path = tmp_path / "file.txt"
    path.write_bytes(b"original\n")
    tools = registry()
    snapshot = file_changes_module._snapshot
    reads = 0

    def snapshot_then_change(checked):
        nonlocal reads
        observed = snapshot(checked)
        if checked == path:
            reads += 1
            if reads == 2:
                # The guard's verification read succeeded; another writer then
                # changes the file before the Tool records that read's stamp.
                path.write_bytes(b"unseen external content\n")
        return observed

    monkeypatch.setattr(file_changes_module, "_snapshot", snapshot_then_change)
    arguments = {"patch": "*** Add File: file.txt\n+replacement"}
    refused = await call(tmp_path, arguments, tools=tools)
    assert refused["error"]["code"] == "file_not_read"
    repeated = await call(tmp_path, arguments, tools=tools)
    assert not repeated["ok"]
    assert repeated["error"]["code"] == "file_modified_since_read"
    assert path.read_bytes() == b"unseen external content\n"


@pytest.mark.asyncio
async def test_post_write_verification_does_not_stamp_a_later_external_change(
    tmp_path, monkeypatch
):
    path = tmp_path / "file.txt"
    path.write_bytes(b"old\n")
    tools = registry()
    snapshot = file_changes_module._snapshot

    def snapshot_then_change(checked):
        observed = snapshot(checked)
        if checked == path and observed.payload == b"new\n":
            path.write_bytes(b"external content\n")
        return observed

    monkeypatch.setattr(file_changes_module, "_snapshot", snapshot_then_change)
    updated = await call(tmp_path, {"patch": update("@@\n-old\n+new")}, tools=tools)
    assert updated["ok"], updated
    repeated = await call(tmp_path, {"patch": "*** Add File: file.txt\n+replacement"}, tools=tools)
    assert not repeated["ok"]
    assert repeated["error"]["code"] == "file_modified_since_read"
    assert path.read_bytes() == b"external content\n"


@pytest.mark.parametrize(
    ("existing", "body", "expected"),
    [
        (None, "", b""),
        (b"old content\n", "\n+", b"\n"),
        (b"old content\n", "\n+false", b"false\n"),
        # An empty existing file needs no read to be replaced.
        (b"\n", "\n+new", b"new\n"),
    ],
)
def test_empty_and_literal_replacements(tmp_path, existing, body, expected):
    path = tmp_path / "file.txt"
    state = FileReadState()
    if existing is not None:
        path.write_bytes(existing)
        if existing.strip():
            state.record_read("session-test", path)
    assert apply(tmp_path, "*** Add File: file.txt" + body, state=state)["ok"]
    assert path.read_bytes() == expected


def test_guard_switch_still_allows_full_replacement(tmp_path, monkeypatch):
    monkeypatch.setattr("core.tools.file_state.FILE_STATE_GUARD_ENABLED", False)
    path = tmp_path / "file.txt"
    path.write_bytes(b"old\n")
    assert apply(tmp_path, "*** Add File: file.txt\n+new")["ok"]
    assert path.read_bytes() == b"new\n"


def test_unchanged_add_counts_as_a_read(tmp_path):
    path = tmp_path / "file.py"
    path.write_bytes(b"broken = (\nnew\n")
    state = FileReadState()
    assert apply(tmp_path, "*** Add File: file.py\n+broken = (\n+new", state=state)["ok"]
    assert state.check_stale("session-test", path) is None


@pytest.mark.asyncio
async def test_read_alias_and_ordered_full_replacements_share_state(tmp_path):
    path = tmp_path / "file.txt"
    path.write_bytes(b"old\n")
    tools = registry(FileReadState(), read=True)
    assert (await call(tmp_path, {"path": str(path)}, tools=tools, name="read"))["ok"]
    result = await call(
        tmp_path,
        {
            "patch": "*** Add File: ./file.txt\n+first\n*** Add File: file.txt\n+second\n"
            "*** Update File: file.txt\n@@\n-second\n+final"
        },
        tools=tools,
    )
    assert text(result) == "Replaced the content of file.txt (1 line)."
    assert path.read_bytes() == b"final\n"


def test_paths_resolve_from_cwd_and_absolute_aliases_share_history(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    path = root / "file.txt"
    path.write_bytes(b"old\n")
    ctx = context(tmp_path, cwd=root)
    assert apply(tmp_path, update("@@\n-old\n+new"), ctx=ctx)["ok"]
    patch = (
        f"*** Update File: {path.as_posix()}\n@@\n-new\n+later\n"
        "*** Update File: ./file.txt\n@@\n-later\n+final"
    )
    assert apply(tmp_path, patch, ctx=ctx)["ok"]
    assert path.read_bytes() == b"final\n"


def test_sequential_operations_use_virtual_state(tmp_path):
    patch = """*** Begin Patch
*** Add File: one.txt
+alpha
+old
*** Update File: one.txt
@@
-old
+new
*** Move File: one.txt -> nested/two.txt
*** Update File: nested/two.txt
@@
-new
+final
*** Add File: obsolete.txt
+temporary
*** Delete File: obsolete.txt
*** End Patch"""
    result = apply(tmp_path, patch)
    assert result["ok"], result
    assert (tmp_path / "nested/two.txt").read_bytes() == b"alpha\nfinal\n"
    assert not (tmp_path / "one.txt").exists()
    assert not (tmp_path / "obsolete.txt").exists()


@pytest.mark.parametrize(
    "operation",
    [
        "*** Move File: file.txt -> moved.txt",
        "*** Update File: file.txt\n*** Move to: moved.txt",
        "*** Update File: file.txt\n*** Move to: moved.txt\n@@\n-old\n+new",
    ],
)
def test_moves_preserve_bytes_permissions_and_prevent_overwrite(tmp_path, operation):
    source = tmp_path / "file.txt"
    source.write_bytes(b"old\r\n")
    if os.name != "nt":
        source.chmod(0o751)
    mode = stat.S_IMODE(source.stat().st_mode)
    assert apply(tmp_path, operation)["ok"]
    assert not source.exists()
    dest = tmp_path / "moved.txt"
    assert dest.read_bytes() == (b"new\r\n" if "+new" in operation else b"old\r\n")
    assert stat.S_IMODE(dest.stat().st_mode) == mode
    source.write_bytes(b"old\n")
    blocked = apply(tmp_path, operation)
    assert not blocked["ok"]
    assert blocked["error"]["code"] == "destination_exists"
    assert source.read_bytes() == b"old\n"


@pytest.mark.parametrize(
    "payload", [b"a\x00b", "original".encode("utf-16"), "original".encode("utf-32"), b"caf\xe9"]
)
def test_binary_and_non_utf8_update_rejected_but_move_delete_supported(tmp_path, payload):
    path = tmp_path / "file.txt"
    path.write_bytes(payload)
    state = FileReadState()
    state.record_read("session-test", path)
    patches = [update("@@\n-a\n+b")]
    if payload.startswith(b"\xff\xfe"):
        refused = apply(tmp_path, "*** Add File: file.txt\n+new")
        assert refused["error"]["code"] == "unsupported_encoding"
        patches.extend(
            [
                "*** Add File: file.txt\n+new",
                "*** Delete File: file.txt\n*** Add File: file.txt\n+new",
            ]
        )
    for patch in patches:
        assert not apply(tmp_path, patch, state=state)["ok"]
        assert path.read_bytes() == payload
    assert apply(tmp_path, "*** Move File: file.txt -> other.bin")["ok"]
    assert (tmp_path / "other.bin").read_bytes() == payload
    assert apply(tmp_path, "*** Delete File: other.bin")["ok"]
    assert not (tmp_path / "other.bin").exists()


# Session shape: Add File text for a Python source file held a NUL character.
@pytest.mark.parametrize(
    ("before", "operation"),
    [
        (None, "*** Add File: file.txt\n+a\x00b"),
        (b"a\n", "*** Update File: file.txt\n@@\n-a\n+a\x00b"),
    ],
)
def test_nul_character_in_new_text_is_refused_with_its_escape_sequence(tmp_path, before, operation):
    path = tmp_path / "file.txt"
    if before is not None:
        path.write_bytes(before)
    result = apply(tmp_path, operation)
    assert result["error"]["code"] == "binary_file"
    assert text(result) == (
        "No file was changed.\n"
        "file.txt: the new text contains a NUL character (U+0000), which only binary files "
        "hold. To produce that character in source code, write its escape sequence instead, "
        "such as \\x00."
    )
    assert (path.read_bytes() if path.exists() else None) == before


def _symlink_or_skip(link: Path, target: Path) -> None:
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError) as error:
        pytest.skip(f"symbolic links are unavailable: {error}")


def _linked_file(tmp_path: Path) -> tuple[Path, Path]:
    (tmp_path / "shared").mkdir()
    target = tmp_path / "shared" / "real.txt"
    target.write_bytes(b"precious\n")
    link = tmp_path / "link.txt"
    _symlink_or_skip(link, target)
    return link, target


@pytest.mark.parametrize(
    ("operation", "content", "moved"),
    [
        ("*** Delete File: link.txt", "Deleted link.txt.", None),
        pytest.param("*** Delete File: link.txt", None, None, id="unreadable-link-entry"),
        ("*** Move File: link.txt -> moved.txt", "Moved link.txt to moved.txt.", "moved.txt"),
        # A later Add at the name creates a file there, never writing through the old link.
        (
            "*** Delete File: link.txt\n*** Add File: link.txt\n+fresh",
            "Replaced the content of link.txt (1 line).",
            None,
        ),
        (
            "*** Move File: link.txt -> moved.txt\n*** Add File: link.txt\n+fresh",
            "Moved link.txt to moved.txt.\nCreated link.txt (1 line).",
            "moved.txt",
        ),
    ],
)
def test_delete_and_move_act_on_the_link_and_keep_its_target(
    tmp_path, operation, content, moved, deny_access, monkeypatch
):
    link, target = _linked_file(tmp_path)
    state = FileReadState()
    # The Session knows the target, so no read guard stands between the Add and it.
    state.record_read("session-test", target.resolve())
    if content is None:
        deny_access(link)

    result = apply(tmp_path, operation, state=state)

    if content is None:
        monkeypatch.undo()
        assert result["error"]["code"] == "file_read_error"
        assert link.is_symlink() and target.read_bytes() == b"precious\n"
        return
    assert text(result) == content
    if "Add File" in operation:
        assert not link.is_symlink() and link.read_bytes() == b"fresh\n"
    else:
        assert not os.path.lexists(link)
    assert target.read_bytes() == b"precious\n"
    if moved:
        assert (tmp_path / moved).is_symlink()
        assert (tmp_path / moved).resolve() == target.resolve()


def test_update_through_a_link_edits_the_target_and_move_to_renames_the_link(tmp_path):
    link, target = _linked_file(tmp_path)

    result = apply(
        tmp_path, "*** Update File: link.txt\n*** Move to: renamed.txt\n@@\n-precious\n+edited"
    )

    # The edit lands in the link's target, and the link itself is renamed.
    assert text(result) == "Updated shared/real.txt (line 1).\nMoved link.txt to renamed.txt."
    assert target.read_bytes() == b"edited\n"
    assert (tmp_path / "renamed.txt").is_symlink()
    assert not os.path.lexists(link)

    # The original target also stays locked for an Update after the Move.
    moved = apply(
        tmp_path,
        "*** Move File: renamed.txt -> next.txt\n*** Update File: next.txt\n@@\n-edited\n+again",
    )
    assert moved["ok"] and (tmp_path / "next.txt").is_symlink()
    assert target.read_bytes() == b"again\n"


def test_a_link_retargeted_while_the_patch_runs_is_not_written_through(tmp_path, monkeypatch):
    link, target = _linked_file(tmp_path)
    elsewhere = tmp_path / "elsewhere.txt"
    elsewhere.write_bytes(b"keep\n")
    original = file_changes_module._run_step

    def retarget_after_first_step(*args, **kwargs):
        original(*args, **kwargs)
        if os.readlink(link) != str(elsewhere):
            link.unlink()
            os.symlink(elsewhere, link)

    monkeypatch.setattr(file_changes_module, "_run_step", retarget_after_first_step)

    result = apply(tmp_path, "*** Add File: first.txt\n+x\n*** Add File: link.txt\n+fresh")

    assert edit_outcome(text(result)) == "partial"
    assert text(result).endswith(
        "Created first.txt (1 line).\nFailed: link.txt now leads to another file than when this "
        "patch started, because a link on its way changed. Send this change again in a separate "
        "call."
    )
    assert elsewhere.read_bytes() == b"keep\n"
    assert target.read_bytes() == b"precious\n"


def test_dangling_links_are_entries_for_delete_and_move_destinations(tmp_path):
    missing = tmp_path / "missing.txt"
    dangling = tmp_path / "dangling.txt"
    _symlink_or_skip(dangling, missing)
    (tmp_path / "source.txt").write_bytes(b"data\n")

    blocked = apply(tmp_path, "*** Move File: source.txt -> dangling.txt")

    assert blocked["error"]["code"] == "destination_exists"
    assert not missing.exists()
    assert (tmp_path / "source.txt").read_bytes() == b"data\n"
    deleted = apply(tmp_path, "*** Delete File: dangling.txt")
    assert deleted["ok"], deleted
    assert not os.path.lexists(dangling)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows directory junctions")
def test_windows_junction_is_deleted_and_moved_as_a_link(tmp_path):
    import _winapi

    (tmp_path / "outside").mkdir()
    secret = tmp_path / "outside" / "secret.txt"
    secret.write_bytes(b"keep\n")
    junction = tmp_path / "junction"
    _winapi.CreateJunction(str(tmp_path / "outside"), str(junction))

    moved = apply(tmp_path, "*** Move File: junction -> renamed")

    assert moved["ok"], moved
    assert not os.path.lexists(junction)
    assert (tmp_path / "renamed" / "secret.txt").read_bytes() == b"keep\n"
    # Removing the junction does not conflict with a file below its target.
    deleted = apply(tmp_path, "*** Delete File: renamed\n*** Add File: outside/sibling.txt\n+new")
    assert deleted["ok"], deleted
    assert not os.path.lexists(tmp_path / "renamed")
    assert secret.read_bytes() == b"keep\n"
    assert (secret.parent / "sibling.txt").read_bytes() == b"new\n"


@pytest.mark.parametrize(
    "source",
    [
        "readme.txt",
        pytest.param(
            "README.txt", marks=pytest.mark.skipif(os.name != "nt", reason="Windows alias")
        ),
    ],
)
def test_case_only_move_renames_the_file(tmp_path, source):
    (tmp_path / "readme.txt").write_bytes(b"hi\n")
    state = FileReadState()

    result = apply(tmp_path, f"*** Move File: {source} -> README.txt", state=state)

    assert result["data"] == {"content": "Moved readme.txt to README.txt."}
    assert os.listdir(tmp_path) == ["README.txt"]
    assert (tmp_path / "README.txt").read_bytes() == b"hi\n"
    # The renamed file counts as read for a later full replacement.
    assert apply(tmp_path, "*** Add File: README.txt\n+hello", state=state)["ok"]


def test_update_with_case_only_move_to_edits_and_renames(tmp_path):
    (tmp_path / "readme.txt").write_bytes(b"hi\n")

    result = apply(tmp_path, update("*** Move to: README.TXT\n@@\n-hi\n+hello", "readme.txt"))

    assert text(result) == "Updated readme.txt (line 1) and moved it to README.TXT."
    assert os.listdir(tmp_path) == ["README.TXT"]
    assert (tmp_path / "README.TXT").read_bytes() == b"hello\n"


WRITE_WARNING = "Warning: Syntax check failed after this write: "


@pytest.mark.parametrize("operation", ["write", "edit"])
@pytest.mark.parametrize("failure", [RecursionError, MemoryError])
def test_parser_resource_failure_keeps_the_successful_file_change(
    tmp_path, monkeypatch, operation, failure
):
    from core.tools import syntax_check

    def fail(_content):
        raise failure()

    monkeypatch.setitem(syntax_check._CHECKERS_BY_SUFFIX, ".py", fail)
    if operation == "edit":
        (tmp_path / "file.py").write_bytes(b"x = 1\n")
        patch = update("@@\n-x = 1\n+x = 2", "file.py")
    else:
        patch = "*** Add File: file.py\n+x = 2"
    result = apply(tmp_path, patch)
    assert result["ok"], result
    assert (tmp_path / "file.py").read_bytes() == b"x = 2\n"
    assert "change was applied" in text(result)
    assert "syntax check could not finish" in text(result)
    assert failure.__name__ in text(result)


@pytest.mark.parametrize(
    ("original", "name", "content", "warning"),
    [
        # The parser reads bytes, so a coding cookie is no error.
        (None, "module.py", "# -*- coding: utf-8 -*-\nx = 1", None),
        (None, "broken.py", "if True:\npass", WRITE_WARNING + "IndentationError"),
        (None, "broken.py", "if True:\n    break", WRITE_WARNING + "SyntaxError"),
        (None, "data.json", '{"a": 1,}', WRITE_WARNING + "JSONDecodeError"),
        (None, "data.json", '{"a": "NaN", "b": [-1.25, 3]}', None),
        (None, "data.json", '{"a": NaN}', WRITE_WARNING + "JSONDecodeError"),
        (None, "config.yaml", "a: 1\n  b: 2\n bad: indent", WRITE_WARNING + "YAMLError"),
        (None, "date.yaml", "date: 2025-02-31", WRITE_WARNING + "YAMLError"),
        (None, "config.yml", "a: 1\nb:\n  - 2", None),
        (None, "stream.yml", "a: !unit 1\n---\nb: !area [2]", None),
        (None, "stream.yml", "a: !unit 1\n---\nb: [", "line 4, column 1"),
        (None, "pyproject.toml", "key = = 1", WRITE_WARNING + "TOMLDecodeError"),
        (None, "pyproject.toml", '[tool]\nname = "x"', None),
        (None, "tab.yml", "name:	value", WRITE_WARNING + "YAMLError"),
        (None, "notes.txt", "this is not { valid json but txt is unchecked", None),
        # A full replacement is checked even where the original did not parse.
        (b"def old(\n", "file.py", "def new(", WRITE_WARNING + "SyntaxError"),
        (b"\xff\x00", "file.py", "def new(", WRITE_WARNING + "SyntaxError"),
        # Python 2 files are not checked; Python 3 rejects their syntax.
        (None, "plugin.py", 'def run(image):\n    print "Size:", image.width', None),
        (None, "py2.py", 'exec "x = 1" in scope', None),
        (None, "py2.py", "os.chmod(path, 0755)", None),
        (None, "py2.py", 'pattern = ur"\\d+"', None),
        (None, "py2.py", "def point(id, (x, y)):\n    return x", None),
        (None, "py2.py", "label = `size`", None),
        (None, "py2.py", "if a <> b:\n    pass", None),
        (None, "py2.py", 'if a: raise ValueError, "bad"', None),
        (None, "py2.py", "mask = 0xFFL", None),
        # A Markdown fence is no Python 2 repr, and 1st is no long literal.
        (None, "broken.py", "```python\nx = 1\n```", WRITE_WARNING + "SyntaxError"),
        (None, "broken.py", "x = 1st_value", WRITE_WARNING + "SyntaxError"),
    ],
)
def test_written_files_are_syntax_checked(tmp_path, original, name, content, warning):
    state = FileReadState()
    if original is not None:
        (tmp_path / name).write_bytes(original)
        state.record_read("session-test", tmp_path / name)
    body = "\n".join("+" + line for line in content.split("\n"))

    result = apply(tmp_path, f"*** Add File: {name}\n{body}", state=state)

    assert result["ok"], result
    if warning is None:
        assert "Warning:" not in text(result)
    else:
        assert warning in text(result)


def test_python_syntax_checks_keep_compiler_warnings_local() -> None:
    from core.tools import syntax_check

    source = "data = (1, 2)[3, 4]"
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", SyntaxWarning)
        # pytest replaces warning filters after collection. Initialize a fresh
        # checker in this scope without reloading the shared module.
        checker = runpy.run_path(syntax_check.__file__)
        assert checker["warning_for_written_file"](Path("edit.py"), source) is None
        compile(source, "other.py", "exec", dont_inherit=True)
    assert [(w.filename, w.category) for w in caught] == [("other.py", SyntaxWarning)]


def test_tagged_yaml_edit_checks_the_structure_without_running_constructors(tmp_path, monkeypatch):
    import yaml

    def unexpected(*args):
        pytest.fail("a syntax check must not construct application values")

    monkeypatch.setitem(yaml.SafeLoader.yaml_constructors, "!unit", unexpected)
    path = tmp_path / "area.yaml"
    path.write_text("length: !unit 1\narea: !area [2]\n", encoding="utf-8")
    result = apply(tmp_path, update("@@\n-area: !area [2]\n+area: !area [3", path.name))
    assert result["ok"], result
    assert "Warning: Syntax check failed after this edit: YAMLError" in text(result)
    assert "line 3, column 1" in text(result)


@pytest.mark.parametrize(
    ("before", "hunk", "warning"),
    [
        ("x = 1\n", "@@\n-x = 1\n+x = 2", None),
        (
            "a = 1\nx = 1\nb = 2\n",
            "@@\n-x = 1\n+x = (1",
            "Warning: Syntax check failed after this edit: SyntaxError",
        ),
        # An error the file had before is not blamed on the edit, and fixing it clears it.
        (
            "def f(:\n    return 1\n",
            "@@\n-    return 1\n+    return 2",
            "Warning: File was already syntactically invalid before this edit",
        ),
        ("def f(:\n    return 1\n", "@@\n-def f(:\n+def f():", None),
        (
            "return 1\n",
            "@@\n-return 1\n+return 2",
            "Warning: File was already syntactically invalid before this edit",
        ),
        # A Python 2 file is not checked, so an edit to it gets no warning.
        ('print "a"\nx = 1\n', '@@\n-x = 1\n+print "b"', None),
    ],
)
def test_edited_files_are_syntax_checked_without_blaming_earlier_errors(
    tmp_path, before, hunk, warning
):
    (tmp_path / "file.py").write_bytes(before.encode())

    result = apply(tmp_path, update(hunk, "file.py"))

    assert result["ok"], result
    if warning is None:
        assert "Warning:" not in text(result)
    else:
        assert warning in text(result)
    if warning and "after this edit" in warning:
        # The lines around the error follow, numbered like read, with a caret under it.
        shown = text(result).split("\n")
        index = next(i for i, line in enumerate(shown) if line.startswith(warning))
        numbered = [line for line in shown[index + 1 :] if "| " in line]
        assert numbered == ["1| a = 1", "2| x = (1", "3| b = 2"]
        caret = next(line for line in shown[index + 1 :] if line.strip() == "^")
        assert caret.index("^") == numbered[1].index("(")


@pytest.mark.parametrize(
    ("newline", "invalid"), [("\r", "]"), ("\r\n", "Infinity"), ("\n", "-Infinity")]
)
def test_json_syntax_location_uses_the_file_line_breaks(tmp_path, newline, invalid):
    path = tmp_path / "plan.json"
    before = newline.join(["{", r'  "note": "\"Infinity -Infinity",', '  "two": 2', "}", ""])
    path.write_bytes(before.encode())
    result = apply(tmp_path, update(f'@@\n-  "two": 2\n+  "two": {invalid}', path.name))

    assert result["ok"], result
    assert path.read_bytes() == before.replace(": 2", ": " + invalid).encode()
    lines = text(result).splitlines()
    line = lines.index(f'3|   "two": {invalid}')
    assert lines[line + 1].index("^") == lines[line].index(invalid)


@pytest.mark.parametrize("written", [True, False], ids=["merged", "left-as-it-was"])
@pytest.mark.parametrize("destinations", [(), ("moved.py",), ("FILE.py",), ("temp.py", "FILE.py")])
@pytest.mark.asyncio
async def test_current_content_stamps_stats_and_notes_an_external_change(
    tmp_path, written, destinations
):
    path = tmp_path / "file.py"
    path.write_bytes(b"value = 1\n")
    state = FileReadState()
    state.record_read("session-test", path)
    path.write_bytes(b"external = True\nvalue = 1\n")
    tracker = ChangeTracker()
    ctx = context(tmp_path, change_tracker=tracker)
    tools = registry(state)
    new = "value = 2" if written else "value = 1"
    result = await tools.dispatch(ctx, {"patch": update(f"@@\n-value = 1\n+{new}", "file.py")})
    assert result["ok"]
    after = f"external = True\n{new}\n".encode()
    assert path.read_bytes() == after
    run_key = (SessionAddress(ctx.project_id, ctx.agent_id, ctx.session_id), ctx.run_id)
    if written:
        assert "Note: file.py changed after this Session last read it" in text(result)
        stats = tracker.peek_run_stats(run_key)
        assert stats["added"] == 1 and stats["removed"] == 1
    for destination in destinations:
        move = f"*** Move File: {path.name} -> {destination}"
        moved = await tools.dispatch(ctx, {"patch": f"*** Begin Patch\n{move}\n*** End Patch"})
        assert moved["ok"], moved
        path = tmp_path / destination
        assert path.read_bytes() == after
        stats = tracker.peek_run_stats(run_key)
        assert {
            entry["path"]: (entry["added"], entry["removed"]) for entry in stats["file_stats"]
        } == {str(tmp_path / "file.py"): (0, 2), str(path): (2, 0)}
    # The Session has still not read the external line: replacing the whole file
    # waits for a read even after a move or a case-only rename.
    add = f"*** Begin Patch\n*** Add File: {path.name}\n+x = 0\n*** End Patch"
    refused = await tools.dispatch(ctx, {"patch": add})
    assert refused["error"]["code"] == "file_modified_since_read"
    assert path.read_bytes() == after
    # The refusal shows the current content, which counts as read.
    assert (await tools.dispatch(ctx, {"patch": add}))["ok"]


@pytest.mark.parametrize("scope_change", [{"project_id": "project"}, {"agent_id": "other-agent"}])
def test_patch_stats_keep_identical_session_and_run_ids_in_separate_scopes(tmp_path, scope_change):
    tracker = ChangeTracker()
    first = context(tmp_path, change_tracker=tracker)
    second = replace(first, **scope_change)
    assert apply(tmp_path, "*** Add File: first.txt\n+one", ctx=first)["ok"]
    assert apply(tmp_path, "*** Add File: second.txt\n+two\n+three", ctx=second)["ok"]
    for ctx, name, added in [(first, "first.txt", 1), (second, "second.txt", 2)]:
        key = (SessionAddress(ctx.project_id, ctx.agent_id, ctx.session_id), ctx.run_id)
        assert tracker.take_run_stats(key) == {
            "files": 1,
            "added": added,
            "removed": 0,
            "paths": [str(tmp_path / name)],
            "file_stats": [{"path": str(tmp_path / name), "added": added, "removed": 0}],
        }


@pytest.mark.skipif(os.name != "nt", reason="Windows path aliases")
def test_overlapping_calls_lock_case_aliases_in_the_same_order(tmp_path, monkeypatch):
    state = FileReadState()
    acquired = []
    original_lock = state.lock_path

    @contextmanager
    def record_lock(path):
        with original_lock(path):
            acquired.append(path)
            yield

    monkeypatch.setattr(state, "lock_path", record_lock)
    orders = []
    for names in (("a.txt", "B.txt"), ("A.txt", "b.txt")):
        acquired.clear()
        result = apply(
            tmp_path,
            "*** Begin Patch\n"
            + "".join(f"*** Add File: {name}\n+content\n" for name in names)
            + "*** End Patch",
            state=state,
        )
        assert result["ok"]
        orders.append(acquired.copy())
        for name in names:
            (tmp_path / name).unlink()

    # Equivalent multi-file calls must not acquire shared locks in reverse order.
    assert len(orders[0]) == 2
    assert orders[0] == orders[1]


@pytest.mark.asyncio
async def test_locking_and_read_stamp_are_shared_with_replacement(tmp_path):
    path = tmp_path / "file.txt"
    path.write_bytes(b"old\n")
    state = FileReadState()
    started = threading.Event()
    result = []

    def worker():
        started.set()
        result.append(apply(tmp_path, update("@@\n-middle\n+final"), state=state))

    with state.lock_path(path):
        thread = threading.Thread(target=worker)
        thread.start()
        assert started.wait(5)
        assert not result
        path.write_bytes(b"middle\n")
    thread.join(5)
    assert not thread.is_alive() and result[0]["ok"]
    assert path.read_bytes() == b"final\n"
    written = apply(tmp_path, "*** Add File: file.txt\n+replacement works", state=state)
    assert written["ok"]
    assert path.read_bytes() == b"replacement works\n"


@pytest.mark.asyncio
async def test_cancelled_call_finishes_its_write_before_cancelling(tmp_path, monkeypatch):
    state = FileReadState()
    tool = registry(state).get("apply_patch")
    entered, release = threading.Event(), threading.Event()
    original = file_changes_module.atomic_write_bytes

    def slow_write(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        original(*args, **kwargs)

    monkeypatch.setattr(file_changes_module, "atomic_write_bytes", slow_write)
    task = asyncio.create_task(
        tool.handler(context(tmp_path), {"patch": "*** Add File: new.txt\n+done"})
    )
    assert await asyncio.to_thread(entered.wait, 5)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (tmp_path / "new.txt").read_bytes() == b"done\n"
    assert state.check_stale("session-test", tmp_path / "new.txt") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "suffix",
    [
        "*** Update File: missing.txt\n@@\n-old\n+new",
        "*** Update File: file.txt\n@@\n-missing\n+new",
        "*** Delete File: missing.txt",
        "*** Add File: file.txt\n+overwrite",
        "*** Delete File: file.txt/",
        "*** Delete File: file.txt/.",
        "*** Delete File: {url}%00",
        "*** Update File: file.txt/\n@@\n-original\n+changed",
        "*** Move File: file.txt -> destination/",
        "*** Update File: file.txt\n*** Move to: destination/\n@@\n-original\n+changed",
    ],
)
async def test_invalid_operation_keeps_successful_siblings(tmp_path, suffix):
    path = tmp_path / "file.txt"
    path.write_bytes(b"original\n")
    patch = "*** Add File: new/created.txt\n+would be new\n" + suffix.format(url=path.as_uri())
    result = await call(tmp_path, {"patch": patch})
    assert result["ok"]
    assert text(result).startswith("1 of 2 changes applied; 1 did not.")
    assert "\nFailed: " in text(result)
    if "{url}" in suffix:
        # A single entry error, without a second whole-call refusal.
        assert text(result).count(path.as_uri() + "%00") == 1
    assert path.read_bytes() == b"original\n"
    assert not (tmp_path / "destination").exists()
    assert (tmp_path / "new/created.txt").read_bytes() == b"would be new\n"


@pytest.mark.parametrize(
    "operation",
    [
        "*** Add File: parent\n+file",
        "*** Update File: file.txt\n*** Move to: parent\n@@\n-old\n+new",
    ],
)
def test_overlapping_paths_do_not_block_independent_file(tmp_path, operation):
    source = tmp_path / "file.txt"
    source.write_bytes(b"old\n")
    result = apply(
        tmp_path,
        operation + "\n*** Add File: parent/child\n+child\n*** Add File: valid.txt\n+done",
    )
    assert source.read_bytes() == b"old\n"
    assert text(result).startswith("1 of 3 changes applied; 2 did not.")
    assert (
        "Failed: parent is used both as a file and as a folder of another path in this patch."
    ) in text(result)
    assert not (tmp_path / "parent").exists()
    assert (tmp_path / "valid.txt").read_bytes() == b"done\n"


@pytest.mark.parametrize(("failing", "written"), [("a.txt", "b.txt"), ("b.txt", "a.txt")])
def test_write_failure_reports_actual_partial_changes(tmp_path, monkeypatch, failing, written):
    original = file_changes_module.atomic_write_bytes

    def fail_one(path, payload, **kwargs):
        if path.name == failing:
            raise OSError("fixture failure")
        original(path, payload, **kwargs)

    monkeypatch.setattr(file_changes_module, "atomic_write_bytes", fail_one)
    result = apply(tmp_path, "*** Add File: a.txt\n+first\n*** Add File: b.txt\n+second")
    assert result["ok"]
    assert text(result).startswith("1 of 2 changes applied; 1 did not.")
    assert f"Created {written} (1 line)." in text(result)
    assert text(result).endswith(
        f"Failed: Could not change {failing}: fixture failure. Check this path before "
        "resending this change."
    )
    assert not (tmp_path / failing).exists()
    assert (tmp_path / written).exists()


def test_failed_move_keeps_source(tmp_path, monkeypatch):
    source = tmp_path / "file.txt"
    source.write_bytes(b"original")

    def fail(*args, **kwargs):
        raise OSError("fixture failure")

    monkeypatch.setattr(file_changes_module, "atomic_write_bytes", fail)
    result = apply(tmp_path, "*** Move File: file.txt -> new.txt")
    assert not result["ok"]
    assert source.read_bytes() == b"original"
    assert not (tmp_path / "new.txt").exists()


@pytest.mark.parametrize("target", ["file.txt", "file.txt/"])
def test_failed_add_blocks_dependent_update_but_not_other_file(tmp_path, target):
    path = tmp_path / "file.txt"
    path.write_bytes(b"unrelated existing content\n")
    result = apply(
        tmp_path,
        f"*** Add File: {target}\n+new file\n"
        "*** Update File: file.txt\n@@\n-unrelated existing content\n+clobbered\n"
        "*** Add File: independent.txt\n+done",
    )
    assert text(result).startswith("1 of 3 changes applied; 2 did not.")
    assert target in text(result)
    assert text(result).endswith(
        "Skipped: file.txt was not tried because an earlier change to file.txt in this patch "
        "did not complete. Resend it together with that change."
    )
    assert path.read_bytes() == b"unrelated existing content\n"
    assert (tmp_path / "independent.txt").read_bytes() == b"done\n"


@pytest.mark.parametrize(
    "move",
    [
        "*** Move File: source.txt -> destination.txt",
        "*** Update File: source.txt\n*** Move to: destination.txt\n@@\n-source\n+changed",
    ],
)
def test_failed_move_never_edits_existing_destination(tmp_path, move):
    source = tmp_path / "source.txt"
    destination = tmp_path / "destination.txt"
    source.write_bytes(b"source\n")
    destination.write_bytes(b"destination\n")
    result = apply(
        tmp_path,
        move + "\n"
        "*** Update File: destination.txt\n@@\n-destination\n+clobbered\n"
        "*** Add File: independent.txt\n+done",
    )
    assert text(result).startswith("1 of 3 changes applied; 2 did not.")
    assert text(result).endswith(
        "\nCreated independent.txt (1 line).\n"
        "Failed: Cannot move to destination.txt: it already exists. Delete it earlier in the "
        "same patch or choose another destination.\n"
        "Skipped: destination.txt was not tried because an earlier change to destination.txt "
        "in this patch did not complete. Resend it together with that change."
    )
    assert source.read_bytes() == b"source\n" and destination.read_bytes() == b"destination\n"


def test_partial_move_reports_destination_and_skips_uncertain_paths(tmp_path, monkeypatch):
    source = tmp_path / "source.txt"
    source.write_bytes(b"keep\n")
    original = Path.unlink

    def fail_source(path, *args, **kwargs):
        if path == source:
            raise PermissionError("fixture cannot remove source")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_source)
    result = apply(
        tmp_path,
        "*** Move File: source.txt -> destination.txt\n"
        "*** Update File: destination.txt\n@@\n-keep\n+clobbered\n"
        "*** Add File: independent.txt\n+done",
    )
    assert result["ok"]
    assert text(result).startswith("1 of 3 changes fully applied; 1 only in part; 1 not at all.")
    assert (
        "Incomplete: Could not change source.txt: fixture cannot remove source. Check this "
        "path before resending this change.\nAlready done: destination.txt. Not done: "
        "source.txt.\nSkipped: destination.txt was not tried"
    ) in text(result)
    assert source.read_bytes() == (tmp_path / "destination.txt").read_bytes() == b"keep\n"


@pytest.mark.parametrize(
    ("body", "summary", "after"),
    [
        (
            "*** Move to: moved.txt\n@@\n-one=old\n+one=new\n"
            "@@\n-completely absent\n+unused\n@@\n-two=old\n+two=new",
            "2 of 4 changes applied; 2 did not.",
            b"one=new\ntwo=new\n",
        ),
        (
            "@@\n-one=old\n+one=new\n@@\n-completely absent\n+unused\n*** Move to: moved.txt",
            "1 of 3 changes applied; 2 did not.",
            b"one=new\ntwo=old\n",
        ),
    ],
)
def test_successful_hunks_stay_in_source_when_update_move_has_failed_hunk(
    tmp_path, body, summary, after
):
    path = tmp_path / "file.txt"
    path.write_bytes(b"one=old\ntwo=old\n")
    result = apply(tmp_path, update(body))
    assert text(result).startswith(summary)
    assert "Failed: file.txt, hunk 2: the lines to replace were not found." in text(result)
    assert text(result).endswith(
        "Skipped: file.txt was not moved to moved.txt because a change to it above failed; "
        "it keeps its name. Resend the move together with the failed change."
    )
    assert path.read_bytes() == after
    assert not (tmp_path / "moved.txt").exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows read-only attribute")
def test_update_of_read_only_file_fails_clearly_without_retry_or_leftovers(tmp_path):
    path = tmp_path / "read-only.txt"
    path.write_bytes(b"a\nb\n")
    path.chmod(stat.S_IREAD)
    try:
        result = apply(tmp_path, update("@@\n-a\n+A", "read-only.txt"))

        assert result["error"]["code"] == "file_write_error"
        assert "read-only" in result["error"]["message"]
        assert "retryable" not in result["error"]
        assert "attempts_made" not in result["error"]
        assert path.read_bytes() == b"a\nb\n"
        assert [entry.name for entry in tmp_path.iterdir()] == ["read-only.txt"]
    finally:
        path.chmod(stat.S_IREAD | stat.S_IWRITE)


# External changes while a patch runs. They are injected at the private planning, commit
# and observation steps of core.tools._file_changes, which no public seam reaches.


@pytest.mark.parametrize(
    "remove_before_staging", [False, True], ids=["during-plan", "before-staging"]
)
def test_external_change_before_staging_is_detected(tmp_path, monkeypatch, remove_before_staging):
    folder = tmp_path / "folder"
    folder.mkdir()
    path = folder / "file.txt"
    path.write_bytes(b"old\n")
    plan = file_changes_module._plan
    commit = file_changes_module._commit

    def racing_plan(*args, **kwargs):
        proposed = plan(*args, **kwargs)
        path.write_bytes(b"external\n")
        return proposed

    def racing_commit(*args, **kwargs):
        path.unlink()
        folder.rmdir()
        return commit(*args, **kwargs)

    if remove_before_staging:
        monkeypatch.setattr(file_changes_module, "_commit", racing_commit)
    else:
        monkeypatch.setattr(file_changes_module, "_plan", racing_plan)
    result = apply(tmp_path, update("@@\n-old\n+new", "folder/file.txt"))
    assert result["error"]["code"] == "file_changed"
    if remove_before_staging:
        assert not folder.exists()
    else:
        assert path.read_bytes() == b"external\n"


def test_external_change_between_hunks_is_not_overwritten(tmp_path, monkeypatch):
    original = file_changes_module._commit
    path = tmp_path / "file.txt"
    path.write_bytes(b"one=old\ntwo=old\n")

    def racing_commit(*args, **kwargs):
        result = original(*args, **kwargs)
        assert path.read_bytes() == b"one=new\ntwo=old\n"
        path.write_bytes(b"external\ntwo=old\n")
        return result

    monkeypatch.setattr(file_changes_module, "_commit", racing_commit)
    result = apply(tmp_path, update("@@\n-one=old\n+one=new\n@@\n-two=old\n+two=new"))
    assert edit_outcome(text(result)) == "partial"
    assert text(result).endswith(
        "Failed: file.txt changed on disk while this patch ran. Read it and resend the "
        "unfinished changes."
    )
    assert path.read_bytes() == b"external\ntwo=old\n"


@pytest.mark.parametrize("interference", ["content", "unavailable", "directory"])
def test_post_write_verification_failure_retains_effect_and_continues_siblings(
    tmp_path, monkeypatch, interference
):
    original_write, original_snapshot = (
        file_changes_module.atomic_write_bytes,
        file_changes_module._snapshot,
    )
    written = False
    path = tmp_path / "a.txt"

    def write_then_interfere(target, payload, **kwargs):
        nonlocal written
        original_write(target, payload, **kwargs)
        if target == path:
            written = True
            if interference == "content":
                path.write_bytes(b"external\n")
            elif interference == "directory":
                path.unlink()
                path.mkdir()

    def snapshot(target):
        if interference == "unavailable" and written and target == path:
            raise PermissionError("fixture observation unavailable")
        return original_snapshot(target)

    monkeypatch.setattr(file_changes_module, "atomic_write_bytes", write_then_interfere)
    monkeypatch.setattr(file_changes_module, "_snapshot", snapshot)
    result = apply(tmp_path, "*** Add File: a.txt\n+requested\n*** Add File: b.txt\n+done")
    assert result["ok"]
    assert edit_outcome(text(result)) == "partial"
    if interference == "directory":
        assert path.is_dir()
    else:
        expected = b"requested\n" if interference == "unavailable" else b"external\n"
        assert path.read_bytes() == expected
    assert (tmp_path / "b.txt").read_bytes() == b"done\n"


def test_move_rechecks_destination_before_deleting_source(tmp_path, monkeypatch):
    original = file_changes_module._snapshot
    source, destination = tmp_path / "source.txt", tmp_path / "destination.txt"
    source.write_bytes(b"source bytes\n")
    observed_written_destination = False

    def snapshot(path):
        nonlocal observed_written_destination
        result = original(path)
        if path == destination and result.payload is not None and not observed_written_destination:
            observed_written_destination = True
            destination.write_bytes(b"external bytes\n")
        return result

    monkeypatch.setattr(file_changes_module, "_snapshot", snapshot)
    ctx = context(tmp_path)
    result = apply(
        tmp_path,
        "*** Update File: source.txt\n@@\n-source bytes\n+changed bytes\n"
        "*** Move File: source.txt -> destination.txt",
        ctx=ctx,
    )
    assert edit_outcome(text(result)) == "partial"
    assert text(result).endswith(
        "Incomplete: destination.txt changed on disk while this patch ran. Read it and resend "
        "the unfinished changes.\nAlready done: destination.txt. Not done: source.txt."
    )
    [effects] = [
        item["files"] for item in ctx.presentation_details if item["type"] == "file_changes"
    ]
    assert {(item["path"], item["change"]) for item in effects} == {
        ("source.txt", "updated"),
        ("destination.txt", "created"),
    }
    assert source.read_bytes() == b"changed bytes\n"
    assert destination.read_bytes() == b"external bytes\n"


def test_delete_detects_a_link_that_appears_during_verification(tmp_path, monkeypatch):
    snapshot = file_changes_module._snapshot
    path, target = tmp_path / "file.txt", tmp_path / "other.txt"
    path.write_bytes(b"would be deleted\n")
    target.write_bytes(b"other content\n")

    def replaced(checked):
        if checked == path and not path.exists():
            _symlink_or_skip(path, target)
        return snapshot(checked)

    monkeypatch.setattr(file_changes_module, "_snapshot", replaced)
    result = apply(tmp_path, "*** Delete File: file.txt\n*** Add File: separate.txt\n+done")
    assert edit_outcome(text(result)) == "partial"
    assert path.is_symlink() and path.read_bytes() == b"other content\n"
    assert (tmp_path / "separate.txt").read_bytes() == b"done\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["source", "destination"])
async def test_entry_move_rechecks_paths_after_creating_parent(tmp_path, monkeypatch, changed):
    source, target = _linked_file(tmp_path)
    destination = tmp_path / "new" / "moved.txt"
    other = tmp_path / "other.txt"
    other.write_bytes(b"external bytes\n")
    original_mkdir = Path.mkdir

    def mkdir_then_change(path, *args, **kwargs):
        original_mkdir(path, *args, **kwargs)
        if path == destination.parent:
            if changed == "source":
                source.unlink()
                os.symlink(other, source)
            else:
                destination.write_bytes(b"external bytes\n")

    monkeypatch.setattr(Path, "mkdir", mkdir_then_change)
    result = await call(tmp_path, {"patch": "*** Move File: link.txt -> new/moved.txt"})

    assert not result["ok"]
    assert result["error"]["code"] == "file_changed"
    assert source.is_symlink()
    assert source.resolve() == (other if changed == "source" else target).resolve()
    if changed == "destination":
        assert destination.read_bytes() == b"external bytes\n"
    else:
        assert not os.path.lexists(destination)
    assert target.read_bytes() == b"precious\n"


def test_replacement_rechecks_bytes_after_guard(tmp_path, monkeypatch):
    path = tmp_path / "file.txt"
    path.write_bytes(b"old\n")
    state = FileReadState()
    state.record_read("session-test", path)
    original = state.check_stale

    def drift(session_id, resolved, **kwargs):
        result = original(session_id, resolved, **kwargs)
        path.write_bytes(b"external change\n")
        return result

    monkeypatch.setattr(state, "check_stale", drift)
    result = apply(tmp_path, "*** Add File: file.txt\n+new", state=state)
    assert result["error"]["code"] == "file_changed"
    assert path.read_bytes() == b"external change\n"


class _WindowsReplaceError(PermissionError):
    """A failed replace carrying a Windows error code, on every platform."""

    def __init__(self, code: int) -> None:
        super().__init__("replace temporarily unavailable")
        self.winerror = code


def sharing_error(code: int = 5) -> OSError:
    return _WindowsReplaceError(code)


def test_windows_retry_replaces_once_without_replaying_earlier_append(tmp_path, monkeypatch):
    (tmp_path / "log.txt").write_bytes(b"start\n")
    (tmp_path / "file.txt").write_bytes(b"old\n")
    original = file_state_module.os.replace
    attempts = []
    sleeps = []

    def flaky_replace(source, target):
        attempts.append(Path(target).name)
        if Path(target).name == "file.txt" and attempts.count("file.txt") <= 2:
            raise sharing_error(32)
        original(source, target)

    monkeypatch.setattr(file_state_module.os, "replace", flaky_replace)
    monkeypatch.setattr(file_state_module.time, "sleep", sleeps.append)
    result = apply(
        tmp_path, "*** Update File: log.txt\n@@\n+done\n*** Update File: file.txt\n@@\n-old\n+new"
    )
    assert text(result) == "Updated log.txt (line 2).\nUpdated file.txt (line 1)."
    assert attempts == ["log.txt", "file.txt", "file.txt", "file.txt"]
    assert len(sleeps) == 2
    assert (tmp_path / "log.txt").read_bytes() == b"start\ndone\n"
    assert (tmp_path / "file.txt").read_bytes() == b"new\n"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["file.txt", "log.txt"]


@pytest.mark.parametrize("changed_path", ["source", "move-source", "move-destination"])
def test_retry_rechecks_source_and_destination_and_keeps_external_changes(
    tmp_path, monkeypatch, changed_path
):
    path = tmp_path / "file.txt"
    path.write_bytes(b"old\n")
    attempts = []

    def busy_replace(source, target):
        attempts.append(target)
        raise sharing_error()

    def external_write(delay):
        changed = tmp_path / "moved.txt" if changed_path == "move-destination" else path
        changed.write_bytes(b"external change\n")

    monkeypatch.setattr(file_state_module.os, "replace", busy_replace)
    monkeypatch.setattr(file_state_module.time, "sleep", external_write)
    patch = (
        "*** Move File: file.txt -> moved.txt"
        if changed_path.startswith("move-")
        else "*** Update File: file.txt\n@@\n-old\n+new"
    )
    result = apply(tmp_path, patch)
    assert result["error"]["code"] == "file_changed"
    assert len(attempts) == 1
    if changed_path == "move-destination":
        assert path.read_bytes() == b"old\n"
        assert (tmp_path / "moved.txt").read_bytes() == b"external change\n"
        assert sorted(p.name for p in tmp_path.iterdir()) == ["file.txt", "moved.txt"]
    else:
        assert path.read_bytes() == b"external change\n"
        assert list(tmp_path.iterdir()) == [path]


@pytest.mark.asyncio
async def test_two_sessions_use_same_path_lock_during_retry(tmp_path, monkeypatch):
    path = tmp_path / "file.txt"
    path.write_bytes(b"first=old\nsecond=old\n")
    tool = registry().get("apply_patch")
    original = file_state_module.os.replace
    attempts = 0

    def flaky_replace(source, target):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise sharing_error()
        original(source, target)

    monkeypatch.setattr(file_state_module.os, "replace", flaky_replace)
    results = await asyncio.gather(
        tool.handler(context(tmp_path), {"patch": update("@@\n-first=old\n+first=new")}),
        tool.handler(
            replace(context(tmp_path), session_id="another-session"),
            {"patch": update("@@\n-second=old\n+second=new")},
        ),
    )
    assert all(result["ok"] for result in results)
    assert path.read_bytes() == b"first=new\nsecond=new\n"


@pytest.mark.parametrize(
    ("code", "following"),
    [
        (5, "added"),
        (5, "skipped"),
        (5, "mixed"),
        (5, None),
        (32, None),
        (28, "added"),
        (None, None),
    ],
)
def test_replace_failure_is_bounded_and_keeps_other_operations(
    tmp_path, monkeypatch, code, following
):
    path = tmp_path / "file.txt"
    path.write_bytes(b"old\n")
    original = file_state_module.os.replace
    attempts = []
    sleeps = []

    def failing_replace(source, target):
        if Path(target) == path:
            attempts.append(target)
            error = OSError("fixture unavailable")
            if code is not None:
                error.winerror = code
            raise error
        original(source, target)

    monkeypatch.setattr(file_state_module.os, "replace", failing_replace)
    monkeypatch.setattr(file_state_module.time, "sleep", sleeps.append)
    patch = "*** Update File: file.txt\n@@\n-old\n+new"
    if following == "added":
        patch += "\n*** Add File: other.txt\n+done"
    elif following in {"skipped", "mixed"}:
        patch += "\n@@\n-new\n+later"
        if following == "mixed":
            patch += "\n*** Update File: missing.txt\n@@\n-old\n+new"
    result = apply(tmp_path, patch)
    retried = code in {5, 32}
    assert 1 < len(attempts) <= 10 if retried else len(attempts) == 1
    tried = f"The write was attempted {len(attempts)} times."
    if following == "added":
        assert edit_outcome(text(result)) == "partial"
        assert "Created other.txt (1 line).\nFailed: Could not change file.txt" in text(result)
        assert (tried in text(result)) is retried
        assert (tmp_path / "other.txt").read_bytes() == b"done\n"
    else:
        error = result["error"]
        assert error["code"] == ("all_changes_failed" if following else "file_write_error")
        if retried and following != "mixed":
            assert error["retryable"] and error["attempts_made"] == len(attempts)
            assert tried in error["message"]
        else:
            assert "retryable" not in error and "attempts_made" not in error
        if code == 32:
            assert error["message"].startswith(
                "No file was changed.\n"
                "Could not change file.txt: another program is using it. file.txt is "
                "unchanged; send this change again after that program has finished, for "
                "example a running test or script."
            )
    assert len(sleeps) == len(attempts) - 1 and sum(sleeps) < 6
    assert path.read_bytes() == b"old\n"
    assert sorted(p.name for p in tmp_path.iterdir()) == (
        ["file.txt", "other.txt"] if following == "added" else ["file.txt"]
    )


@pytest.mark.skipif(os.name != "nt", reason="Windows sharing and lock violations")
@pytest.mark.parametrize("how", ["open", "lock"])
def test_a_file_another_program_holds_is_named_with_that_reason(tmp_path, how):
    path = tmp_path / "file.txt"
    path.write_bytes(b"old\n")

    # Windows reports both as "permission denied"; a failed read also names no file.
    with held_by_another_program(path, how):
        result = apply(tmp_path, "*** Update File: file.txt\n@@\n-old\n+new")

    assert result["error"]["code"] == "file_read_error"
    assert result["error"]["message"] == (
        "No file was changed.\nCould not read file.txt: another program is using it."
    )
    assert path.read_bytes() == b"old\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["write", "apply_patch", "link_move"])
@pytest.mark.parametrize("parent_kind", ["file", "directory", "unreadable", "io_failure"])
async def test_parent_file_obstruction_is_reported_without_changing_it(
    tmp_path, monkeypatch, tool, parent_kind
):
    obstruction = tmp_path / "parent"
    if parent_kind == "file":
        obstruction.write_bytes(b"keep")
    else:
        obstruction.mkdir()
    requested = obstruction / "child.txt"
    if tool == "link_move":
        link, target = _linked_file(tmp_path)
    # Windows reaches mkdir after observing the child as missing; POSIX can
    # report ENOTDIR while observing it. Exercise the Windows failure on both.
    snapshot = file_changes_module._snapshot

    def missing_child(path):
        return file_changes_module._ABSENT if path == requested else snapshot(path)

    monkeypatch.setattr(file_changes_module, "_snapshot", missing_child)
    if parent_kind != "file":
        # Python 3.14's non-strict is_dir returns False when a directory's
        # status cannot be read. mkdir then preserves its original EEXIST.
        isdir = os.path.isdir

        def unchecked(path):
            return False if Path(path) == obstruction else isdir(path)

        monkeypatch.setattr(os.path, "isdir", unchecked)
    if parent_kind in {"unreadable", "io_failure"}:
        stat = os.stat
        error_type, code = (
            (PermissionError, errno.EACCES) if parent_kind == "unreadable" else (OSError, errno.EIO)
        )

        def unavailable(path, *args, **kwargs):
            if isinstance(path, (str, os.PathLike)) and Path(path) == obstruction:
                raise error_type(code, "localized test failure", str(obstruction))
            return stat(path, *args, **kwargs)

        monkeypatch.setattr(os, "stat", unavailable)
    if tool == "write":
        arguments = {"path": "parent/child.txt", "content": "new"}
    elif tool == "link_move":
        arguments = {"patch": "*** Move File: link.txt -> parent/child.txt"}
    else:
        arguments = {"patch": "*** Add File: parent/child.txt\n+new"}
    result = await call(tmp_path, arguments, name="write" if tool == "write" else "apply_patch")

    assert result["error"]["code"] == "file_write_error"
    if parent_kind == "file":
        assert "parent is a file, not a directory" in text(result)
        assert "it already exists" not in text(result)
        assert obstruction.read_bytes() == b"keep"
    else:
        assert "parent is a file" not in text(result)
        assert "does not exist" not in text(result)
        assert "parent" in text(result)
        assert "localized test failure" not in text(result)
        if parent_kind in {"unreadable", "io_failure"}:
            assert "could not be checked" in text(result)
        monkeypatch.undo()
        assert obstruction.is_dir()
    assert not requested.exists()
    if tool == "link_move":
        assert link.is_symlink()
        assert target.read_bytes() == b"precious\n"

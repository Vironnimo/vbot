"""Remote reads and mutations retain their target and original-content preconditions."""

import errno
import posixpath
from contextlib import nullcontext
from dataclasses import replace
from pathlib import PurePosixPath
from stat import S_IFDIR, S_IFLNK, S_IFREG
from unittest.mock import Mock

import pytest

from core.computers.ssh import SftpClient, SftpStat, SshDirectory, SshError, SshOutcomeUnknown
from core.permissions import (
    BoundaryContext,
    PermissionBoundary,
    PermissionDenied,
    normalize_permission_rules,
)
from core.tools._ssh_files import MAX_EDIT_BYTES
from tests.core.tools.apply_patch_test_support import call, context, registry, text, update


class _Host:
    """SFTP entries with strict canonicalization, including traversed links and '..'."""

    def __init__(self, directory):
        self.directory = directory
        root = PurePosixPath(directory.path)
        self.files = {}
        self.dirs = {str(root), *(str(parent) for parent in root.parents)}
        self.links = {}
        self.modes = {}
        self.client = Mock(spec=SftpClient)
        self.client.realpath.side_effect = self.resolve
        self.client.stat.side_effect = self.stat
        self.client.readlink.side_effect = self.links.__getitem__
        self.client.read_bytes.side_effect = self.read
        self.client.write_bytes.side_effect = self.create
        self.client.rename.side_effect = self.client.replace.side_effect = self.rename
        self.client.chmod.side_effect = self.modes.__setitem__
        self.client.mkdir.side_effect = self.mkdir
        self.client.remove.side_effect = self.files.pop
        self.client.listdir_attr.side_effect = lambda root: [
            (PurePosixPath(name).name, self.stat(name))
            for name in self.files
            if posixpath.dirname(name) == root
        ]

    def resolve(self, name, *, follow_symlinks=True, hops=0):
        if hops > 16:
            raise OSError(errno.ELOOP, "symlink loop")
        if name == ".":
            return self.directory.path
        here = "/"
        parts = PurePosixPath(name).parts[1:]
        for index, part in enumerate(parts):
            if here not in self.dirs:
                raise NotADirectoryError(here)
            if part == "..":
                here = posixpath.dirname(here)
                continue
            here = posixpath.join(here, part)
            entries = self.files.keys() | self.dirs | self.links.keys()
            if self.directory.platform == "windows":
                here = next((s for s in entries if s.casefold() == here.casefold()), here)
            if here not in entries:
                raise FileNotFoundError(here)
            if here in self.links and (follow_symlinks or index != len(parts) - 1):
                target = self.links[here]
                if self.directory.platform == "windows":
                    target = target.replace("\\", "/")
                    if target[1:2] == ":":
                        target = "/" + target
                here = self.resolve(posixpath.join(posixpath.dirname(here), target), hops=hops + 1)
        return here

    def stat(self, name, *, follow_symlinks=True):
        path = self.resolve(name, follow_symlinks=follow_symlinks)
        if path in self.dirs:
            return SftpStat(0, S_IFDIR | 0o755, 100)
        if path in self.links:
            return SftpStat(0, S_IFLNK | 0o777, 100)
        return SftpStat(len(self.files[path]), S_IFREG | self.modes.get(path, 0o644), 100)

    def read(self, name, *, limit):
        data = self.files[self.resolve(name)]
        if len(data) > limit:
            raise ValueError("too large")
        return data

    def mkdir(self, name):
        self.resolve(posixpath.dirname(name))
        self.dirs.add(name)

    def create(self, name, data, *, exclusive, create_mode):
        self.resolve(posixpath.dirname(name))
        assert exclusive and name not in self.files
        self.files[name] = data
        self.modes[name] = 0o666 if self.directory.platform == "windows" else create_mode

    def rename(self, source, target):
        self.files[target] = self.files.pop(source)
        self.modes[target] = self.modes.pop(source)


@pytest.mark.asyncio
async def test_ssh_listing_resolves_each_symlink_once_and_reports_lost_connections(
    tmp_path, monkeypatch
):
    directory = SshDirectory("devbox", "/repo")
    host = _Host(directory)
    host.files["/repo/file"] = b"abc"
    host.dirs.add("/repo/sub")
    host.links.update(
        {
            "/repo/doc": "file",
            "/repo/dir": "sub",
            "/repo/dangling": "missing",
            "/repo/loop": "loop",
            "/repo/opaque": "file",
        }
    )

    def target_stat(name, *, follow_symlinks=True):
        if name == "/repo/opaque" and follow_symlinks:
            # SSH_FX_FAILURE can reach the caller as OSError with no errno.
            raise OSError("Failure")
        return host.stat(name, follow_symlinks=follow_symlinks)

    host.client.stat.side_effect = target_stat
    host.client.listdir_attr.side_effect = lambda _: [
        (name, host.stat("/repo/" + name, follow_symlinks=False))
        for name in ("file", "doc", "dir", "dangling", "loop", "opaque")
    ]
    monkeypatch.setattr(SshDirectory, "sftp", lambda self: nullcontext(host.client))
    tools = registry(read=True)
    result = await call(tmp_path, {"path": "."}, tools=tools, name="read", ssh_directory=directory)
    assert result["ok"], result
    assert result["data"]["content"].splitlines()[1:] == [
        "dangling",
        "dir/",
        "doc  3 B",
        "file  3 B",
        "loop",
        "opaque",
    ]
    target_stats = [
        args[0]
        for args, kwargs in host.client.stat.call_args_list
        if args[0] in host.links and kwargs.get("follow_symlinks", True)
    ]
    assert sorted(target_stats) == sorted(host.links)

    def disconnect(name, *, follow_symlinks=True):
        if name == "/repo/doc":
            raise SshError("SFTP connection lost during stat")
        return host.stat(name, follow_symlinks=follow_symlinks)

    host.client.stat.side_effect = disconnect
    failed = await call(tmp_path, {"path": "."}, tools=tools, name="read", ssh_directory=directory)
    assert not failed["ok"] and failed["data"] is None
    assert failed["error"]["code"] == "file_read_error"
    assert "SFTP connection lost during stat" in failed["error"]["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["linux", "windows"])
async def test_ssh_file_tools_share_remote_content_and_host_scoped_read_authority(
    tmp_path, monkeypatch, platform
):
    directory = SshDirectory(
        "devbox", "C:/Repo" if platform == "windows" else "/repo", platform=platform
    )
    host = _Host(directory)
    root = directory.path.upper() if platform == "windows" else directory.path
    host.dirs.remove(directory.path)
    host.dirs.add(root)
    path = root + "/example.txt"
    local = tmp_path / "example.txt"
    local.write_bytes(b"server file")
    host.files[path] = b"on host\n"
    client, remote = host.client, host.files
    monkeypatch.setattr(SshDirectory, "sftp", lambda self: nullcontext(client))
    tools = registry(read=True)

    async def invoke(name, arguments, target=directory):
        return await call(tmp_path, arguments, tools=tools, name=name, ssh_directory=target)

    worked = []
    # Chat commits the paths of each persisted Tool Result after dispatch.
    ctx = context(
        tmp_path, ssh_directory=directory, worked_paths_hook=lambda _, paths: worked.extend(paths)
    )
    observed = await tools.dispatch(ctx, {"patch": update("@@\n-on host\n+on host", path)})
    assert observed["ok"] and "example.txt" in text(observed)
    assert root not in text(observed)
    ctx._commit_worked_paths()
    assert (directory.host, path) in worked

    assert "example.txt" in text(await invoke("read", {"path": "."}))
    spelling = path.lower() if platform == "windows" else "example.txt"
    assert "1| on host" in text(await invoke("read", {"path": spelling, "pattern": "on host"}))
    assert "1| on host" in text(await invoke("read", {"path": "missing/../example.txt"}))
    client.open_read.assert_not_called()  # The probe and the text decoder share the snapshot.
    write = {"path": "example.txt", "content": "replaced\n"}
    other = await invoke("write", write, SshDirectory("another", directory.path, platform=platform))
    assert other["error"]["code"] == "file_not_read"
    assert remote[path] == b"on host\n"
    # Same size and mtime as the original read, different bytes.
    remote[path] = b"changed\n"
    stale = await invoke("write", write)
    assert stale["error"]["code"] == "file_modified_since_read"
    assert remote[path] == b"changed\n"
    assert (await invoke("write", write))["ok"]
    assert remote[path] == b"replaced\n"
    if platform == "windows":
        client.chmod.assert_not_called()
    else:
        assert host.modes[path] == 0o644
        client.chmod.assert_called()
    assert directory.path + "/missing" not in host.dirs
    assert (
        await invoke(
            "edit",
            {
                "path": "example.txt",
                "edits": [
                    {"old_string": "replaced", "new_string": "edited"},
                ],
            },
        )
    )["ok"]
    assert remote[path] == b"edited\n"
    assert (await invoke("apply_patch", {"patch": update("@@\n-edited\n+patched", path)}))["ok"]
    assert remote == {path: b"patched\n"}
    assert local.read_bytes() == b"server file"
    # Windows drops a trailing dot on write; the named target must never be substituted.
    invalid = await invoke(
        "write",
        {"path": "example.txt.", "content": "wrong"},
        SshDirectory("windows", "C:/repo", platform="windows"),
    )
    assert invalid["error"]["code"] == "invalid_path"
    assert remote == {path: b"patched\n"}

    # A lost reply to the installing rename cannot be reported as "nothing changed".
    def interrupted(source, target):
        host.rename(source, target)
        raise SshOutcomeUnknown("The SFTP operation was interrupted.")

    client.replace.side_effect = interrupted
    uncertain = await invoke("write", {"path": "example.txt", "content": "uncertain\n"})
    assert uncertain["error"]["code"] == "tool_execution_error"
    assert "No file was changed" not in text(uncertain)
    assert remote == {path: b"uncertain\n"}
    assert local.read_bytes() == b"server file"


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["linux", "windows"])
@pytest.mark.parametrize("name", ["edit", "apply_patch"])
async def test_explicit_targets_must_agree_on_the_execution_host(
    tmp_path, monkeypatch, platform, name
):
    directory = SshDirectory(
        "devbox", "C:/repo" if platform == "windows" else "/repo", platform=platform
    )
    host = _Host(directory)
    monkeypatch.setattr(SshDirectory, "sftp", lambda self: nullcontext(host.client))
    tools = registry()

    async def create(root, item):
        args = (
            {"path": root, "edits": [{"path": item, "old_string": "", "new_string": "new"}]}
            if name == "edit"
            else {"path": root, "patch": f"*** Add File: {item}\n+new"}
        )
        return await call(tmp_path, args, name=name, tools=tools, ssh_directory=directory)

    for root, item in (("/file", ".//file"), ("~/file", "./~/file")):
        refused = await create(root, item)
        assert refused["error"]["code"] == "invalid_arguments"
    assert not host.files
    result = await create("sub/file", r"sub\file")
    if platform == "windows":
        assert result["ok"], result
        assert host.files == {directory.path + "/sub/file": b"new\n"}
    else:
        assert result["error"]["code"] == "invalid_arguments"
        assert not host.files


@pytest.mark.asyncio
async def test_ssh_ancestors_and_links_preserve_target_identity(tmp_path, monkeypatch):
    directory = SshDirectory("devbox", "C:/Repo", "windows")
    host = _Host(directory)
    host.dirs.update({"/D:", "/D:/Docs", "/D:/Docs/sub"})
    host.files["/D:/Docs/example.txt"] = b"before"
    host.links.update(
        {
            "/C:/Repo/linked": "D:\\Docs\\sub",
            "/C:/Repo/dangling": "D:\\Docs\\new\\link.txt",
            "/C:/Repo/cycle": "cycle",
        }
    )
    monkeypatch.setattr(SshDirectory, "sftp", lambda self: nullcontext(host.client))
    tools = registry(read=True)

    async def invoke(name, args):
        return await call(tmp_path, args, name=name, tools=tools, ssh_directory=directory)

    assert (await invoke("read", {"path": "linked/../example.txt"}))["ok"]
    # Same identity as read, including differently cased parents and a missing component.
    assert (await invoke("write", {"path": "d:/docs/missing/../example.txt", "content": "after"}))[
        "ok"
    ]
    assert "/D:/Docs/missing" not in host.dirs
    assert (await invoke("write", {"path": "dangling", "content": "through the link"}))["ok"]
    assert host.files["/D:/Docs/new/link.txt"] == b"through the link\n"
    host.client.mkdir.assert_called_once_with("/D:/Docs/new")
    cycle = await invoke("write", {"path": "cycle", "content": "wrong"})
    assert cycle["error"]["code"] == "invalid_path"
    assert "/C:/Repo/cycle" not in host.files
    assert (await invoke("read", {"path": "/C:"}))["ok"]
    assert (await invoke("read", {"path": "~/linked/../example.txt"}))["ok"]
    not_a_folder = await invoke(
        "write", {"path": "D:/Docs/example.txt/../other", "content": "wrong"}
    )
    assert not_a_folder["error"]["code"] == "invalid_path"
    root = await invoke(
        "apply_patch", {"patch": "*** Begin Patch\n*** Delete File: linked/..\n*** End Patch"}
    )
    assert root["error"]["code"] == "not_a_file"
    host.client.remove.assert_not_called()

    # A cyclic link is unreadable as content but still has a removable entry.
    host.client.remove.side_effect = host.links.pop
    deleted = await invoke(
        "apply_patch", {"patch": "*** Begin Patch\n*** Delete File: cycle\n*** End Patch"}
    )
    assert deleted["ok"] and "/C:/Repo/cycle" not in host.links

    host.client.mkdir.side_effect = PermissionError(errno.EACCES, "permission denied")
    denied = await invoke("write", {"path": "denied/new", "content": "wrong"})
    assert denied["error"]["code"] == "file_write_error"
    assert "denied" in text(denied).lower()
    assert "no such file" not in text(denied).lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["edit", "apply_patch"])
async def test_interrupted_ssh_batch_reports_confirmed_diffs_and_stops(tmp_path, monkeypatch, name):
    directory = SshDirectory("devbox", "/repo")
    host = _Host(directory)
    paths = ["first.txt", "second.txt", "third.txt"]
    for filename in paths:
        host.files["/repo/" + filename] = b"before\n"

    def lose_second_reply(source, target):
        host.rename(source, target)
        if target == "/repo/second.txt":
            raise SshOutcomeUnknown("reply lost")

    host.client.replace.side_effect = lose_second_reply
    monkeypatch.setattr(SshDirectory, "sftp", lambda self: nullcontext(host.client))
    args = (
        {"edits": [{"path": path, "old_string": "before", "new_string": "after"} for path in paths]}
        if name == "edit"
        else {
            "patch": "*** Begin Patch\n"
            + "".join(f"*** Update File: {path}\n@@\n-before\n+after\n" for path in paths)
            + "*** End Patch"
        }
    )
    ctx = replace(context(tmp_path, ssh_directory=directory), tool_name=name)
    result = await registry().dispatch(ctx, args)
    assert result["error"]["code"] == "tool_execution_error"
    message = text(result)
    assert "second.txt" in message and "Updated first.txt" in message and "after" in message
    assert ctx.presentation_details[0]["files"][0]["path"] == "first.txt"
    assert host.files == {
        "/repo/first.txt": b"after\n",
        "/repo/second.txt": b"after\n",
        "/repo/third.txt": b"before\n",
    }


@pytest.mark.asyncio
async def test_ssh_file_edits_enforce_limit_and_reuse_mismatch_snapshot(tmp_path, monkeypatch):
    directory = SshDirectory("devbox", "/repo")
    host = _Host(directory)
    monkeypatch.setattr(SshDirectory, "sftp", lambda self: nullcontext(host.client))
    path = "/repo/edit.txt"
    host.files[path] = b"before"
    args = {"path": "edit.txt", "edits": [{"old_string": "absent", "new_string": "edit"}]}
    result = await call(tmp_path, args, name="edit", ssh_directory=directory)
    assert result["error"]["code"] == "text_not_found"
    host.client.read_bytes.assert_called_once_with(path, limit=MAX_EDIT_BYTES)
    # Use a smaller enforced limit to exercise the same refusal without a 16 MiB fixture.
    monkeypatch.setattr("core.tools._ssh_files.MAX_EDIT_BYTES", 4)
    too_large = await call(tmp_path, args, name="edit", ssh_directory=directory)
    assert too_large["error"]["code"] == "file_read_error"
    host.client.write_bytes.assert_not_called()


def _restricted(tmp_path):
    return PermissionBoundary.build(
        normalize_permission_rules({"write": "scratch"}),
        BoundaryContext(workdir=tmp_path, home=tmp_path, data_dir=tmp_path / "data"),
    )


@pytest.mark.asyncio
async def test_file_tools_require_live_ssh_access_before_connection_and_after_read(
    tmp_path, monkeypatch
):
    directory = SshDirectory("devbox", "/repo")
    restricted = _restricted(tmp_path)
    connect = Mock(side_effect=AssertionError("unexpected SFTP connection"))
    monkeypatch.setattr(SshDirectory, "sftp", connect)
    tools = registry(read=True)
    for name, args in [
        ("read", {"path": "a"}),
        ("write", {"path": "a", "content": "x"}),
        ("edit", {"path": "a", "edits": [{"old_string": "x", "new_string": "y"}]}),
        ("apply_patch", {"patch": update("@@\n-x\n+y")}),
    ]:
        result = await call(
            tmp_path, args, tools=tools, name=name, ssh_directory=directory, permissions=restricted
        )
        assert result["error"]["code"] == "permission_denied"
    connect.assert_not_called()

    host = _Host(directory)
    host.files["/repo/private.png"] = b"\x89PNG\r\n\x1a\nprivate"
    monkeypatch.setattr(SshDirectory, "sftp", lambda self: nullcontext(host.client))

    async def live_boundary(force):
        boundary = restricted if host.client.read_bytes.called else PermissionBoundary.UNRESTRICTED
        return boundary, None

    ctx = replace(
        context(tmp_path, ssh_directory=directory, approval_refresh_hook=live_boundary),
        tool_name="read",
    )
    with pytest.raises(PermissionDenied):
        await tools.dispatch(ctx, {"path": "private.png"})
    assert host.client.read_bytes.called
    assert not ctx.result_media
    # A withheld read confers no authority to overwrite that content.
    result = await call(
        tmp_path,
        {"path": "private.png", "content": "changed"},
        name="write",
        tools=tools,
        ssh_directory=directory,
    )
    assert result["error"]["code"] == "file_not_read"

    monkeypatch.setattr(SshDirectory, "sftp", Mock(side_effect=SshError("SSH host unavailable")))
    result = await call(tmp_path, {"path": "a"}, name="read", tools=tools, ssh_directory=directory)
    assert result["error"]["code"] == "file_read_error"
    assert "SSH host unavailable" in text(result)


@pytest.mark.asyncio
async def test_ssh_read_looks_again_once_an_earlier_command_created_the_file(tmp_path, monkeypatch):
    directory = SshDirectory("devbox", "/repo")
    host = _Host(directory)
    monkeypatch.setattr(SshDirectory, "sftp", lambda self: nullcontext(host.client))

    async def command_ends():
        host.files["/repo/chart.txt"] = b"rendered\n"

    ctx = context(tmp_path, ssh_directory=directory, _earlier_calls_hook=lambda _tool: command_ends)
    result = await registry(read=True).dispatch(
        replace(ctx, tool_name="read"), {"path": "chart.txt"}
    )
    assert "1| rendered" in text(result)

"""Remote reads and mutations retain their target and original-content preconditions."""

from contextlib import nullcontext
from pathlib import PurePosixPath
from stat import S_IFDIR, S_IFREG
from unittest.mock import Mock

import pytest

from core.computers._sftp import SftpClient, SftpStat
from core.computers.ssh import SshDirectory, SshOutcomeUnknown
from tests.core.tools.apply_patch_test_support import call, context, registry, text, update


@pytest.mark.asyncio
async def test_ssh_file_tools_share_remote_content_and_host_scoped_read_authority(
    tmp_path, monkeypatch
):
    directory = SshDirectory("devbox", "/repo")
    path = "/repo/example.txt"
    local = tmp_path / "example.txt"
    local.write_bytes(b"server file")
    remote = {path: b"on host\n"}
    client = Mock(spec=SftpClient)
    client.realpath.side_effect = str
    client.read_bytes.side_effect = lambda name, **kwargs: remote[name]

    def stat_entry(name, **kwargs):
        if name in ("/", "/repo"):
            return SftpStat(0, S_IFDIR | 0o755, 100)
        if name not in remote:
            raise FileNotFoundError(name)
        return SftpStat(len(remote[name]), S_IFREG | 0o644, 100)

    def create(name, data, *, exclusive, create_mode):
        assert exclusive and name not in remote
        remote[name] = data

    def rename(source, target):
        remote[target] = remote.pop(source)

    client.stat.side_effect = stat_entry
    client.listdir_attr.side_effect = lambda root: [
        (PurePosixPath(name).name, stat_entry(name))
        for name in remote
        if str(PurePosixPath(name).parent) == root
    ]
    client.write_bytes.side_effect = create
    client.rename.side_effect = client.replace.side_effect = rename
    client.remove.side_effect = remote.pop
    monkeypatch.setattr(SshDirectory, "sftp", lambda self: nullcontext(client))
    tools = registry(read=True)

    async def invoke(name, arguments, target=directory):
        return await call(tmp_path, arguments, tools=tools, name=name, ssh_directory=target)

    worked = []
    # Chat commits the paths of each persisted Tool Result after dispatch.
    ctx = context(
        tmp_path, ssh_directory=directory, worked_paths_hook=lambda _, paths: worked.extend(paths)
    )
    await tools.dispatch(ctx, {"patch": update("@@\n-on host\n+on host", path)})
    ctx._commit_worked_paths()
    assert (directory.host, path) in worked

    assert "example.txt" in text(await invoke("read", {"path": "."}))
    assert "1| on host" in text(await invoke("read", {"path": "example.txt"}))
    write = {"path": "example.txt", "content": "replaced\n"}
    other = await invoke("write", write, SshDirectory("another", "/repo"))
    assert other["error"]["code"] == "file_not_read"
    assert remote[path] == b"on host\n"
    # Same size and mtime as the original read, different bytes.
    remote[path] = b"changed\n"
    stale = await invoke("write", write)
    assert stale["error"]["code"] == "file_modified_since_read"
    assert remote[path] == b"changed\n"
    assert (await invoke("write", write))["ok"]
    assert remote[path] == b"replaced\n"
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
        rename(source, target)
        raise SshOutcomeUnknown("The SFTP operation was interrupted.")

    client.replace.side_effect = interrupted
    uncertain = await invoke("write", {"path": "example.txt", "content": "uncertain\n"})
    assert uncertain["error"]["code"] == "tool_execution_error"
    assert "No file was changed" not in text(uncertain)
    assert remote == {path: b"uncertain\n"}
    assert local.read_bytes() == b"server file"

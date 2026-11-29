"""An in-memory SFTP namespace for SSH Project inputs."""

from __future__ import annotations

import posixpath
import stat

from core.computers._sftp import SftpStat


class Files:
    def __init__(self, root: str = "/repo") -> None:
        self.root = root
        self.files: dict[str, bytes] = {}
        self.links: dict[str, str] = {}
        self.reads: list[str] = []
        self.windows = root.startswith("/C:")

    def key(self, name: str) -> str:
        relative = posixpath.relpath(name, self.root)
        return relative.lower() if self.windows else relative

    def realpath(self, path: str) -> str:
        key = self.key(path)
        target = self.links.get(key, key)
        return posixpath.normpath(posixpath.join(self.root, target))

    def stat(self, path: str, *, follow_symlinks: bool = True) -> SftpStat:
        key = self.key(path)
        if key in self.links:
            if follow_symlinks:
                return self.stat(self.realpath(path))
            return SftpStat(0, stat.S_IFLNK, 0)
        if key in self.files:
            return SftpStat(len(self.files[key]), stat.S_IFREG, 0)
        if key == "." or any(name.startswith(key + "/") for name in (*self.files, *self.links)):
            return SftpStat(0, stat.S_IFDIR, 0)
        raise FileNotFoundError(path)

    def scandir(self, path: str, *, limit: int) -> tuple[list[tuple[str, None]], bool]:
        key = self.key(path) + "/"
        children = sorted(
            {
                name.removeprefix(key).split("/")[0]
                for name in (*self.files, *self.links)
                if name.startswith(key)
            }
        )
        return [(name, None) for name in children[:limit]], len(children) > limit

    def read_bytes(self, path: str, *, limit: int) -> bytes:
        self.reads.append(path)
        data = self.files[self.key(path)]
        assert len(data) <= limit
        return data

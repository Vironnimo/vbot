from __future__ import annotations

import os
from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest

from tests.conftest import _selected_shard, in_shard

TEST_PATHS = [PurePosixPath(f"tests/core/test_module_{n}.py") for n in range(500)]


@pytest.mark.parametrize("count", [1, 2, 3, 4])
def test_shards_partition_test_files_across_platforms(count: int) -> None:
    linux_root = PurePosixPath("/checkout")
    windows_root = PureWindowsPath("C:/vBot")
    shards = [
        {path for path in TEST_PATHS if in_shard(linux_root / path, linux_root, index, count)}
        for index in range(1, count + 1)
    ]

    assert sum(len(shard) for shard in shards) == len(TEST_PATHS)
    assert set().union(*shards) == set(TEST_PATHS)
    assert all(shards)
    for index, shard in enumerate(shards, start=1):
        assert shard == {
            path
            for path in TEST_PATHS
            if in_shard(windows_root / str(path).upper(), windows_root, index, count)
        }


@pytest.mark.parametrize("value", ["2", "0/3", "4/3", "a/b"])
def test_invalid_shard_setting_is_a_usage_error(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("VBOT_TEST_SHARD", value)

    with pytest.raises(pytest.UsageError):
        _selected_shard()


def test_undo_keeps_the_test_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    home = Path.home()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    assert Path.home() == tmp_path

    monkeypatch.undo()

    assert Path.home() == home
    assert os.environ["HOME"] == os.environ["USERPROFILE"] == str(home)

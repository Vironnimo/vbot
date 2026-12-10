"""Mixer ownership and recording interest across workers and process lifetimes."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from queue import Queue
from textwrap import dedent
from threading import Thread

from desktop.speech._ducking_ownership import DuckingOwnership


def test_recordings_share_interest_until_the_last_release(tmp_path: Path) -> None:
    directory = tmp_path / "ducking"
    owner = DuckingOwnership(directory)
    other = DuckingOwnership(directory)
    try:
        assert owner.try_acquire()
        assert not owner.has_interest()
        assert not other.try_acquire()

        owner.set_interested(True)
        other.set_interested(True)
        owner.set_interested(False)
        assert owner.has_interest()
        assert not other.try_acquire()

        other.set_interested(False)
        assert not owner.has_interest()
        assert not other.try_acquire()

        owner.release()
        assert other.try_acquire()
    finally:
        owner.close()
        other.close()


def test_abrupt_process_exit_releases_mixer_and_recording_interest(tmp_path: Path) -> None:
    child_code = dedent("""
        import os
        import sys
        from pathlib import Path

        from desktop.speech._ducking_ownership import DuckingOwnership

        owner = DuckingOwnership(Path(sys.argv[1]))
        owner.set_interested(True)
        assert owner.try_acquire()
        sys.stdout.buffer.write(b'1')
        sys.stdout.buffer.flush()
        sys.stdin.buffer.read(1)
        os._exit(41)
    """)
    executable = getattr(sys, "_base_executable", None) or sys.executable
    observer = DuckingOwnership(tmp_path)
    try:
        with subprocess.Popen(
            [executable, "-c", child_code, str(tmp_path)],
            cwd=Path(__file__).resolve().parents[3],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        ) as child:
            assert child.stdin is not None and child.stdout is not None
            stdout = child.stdout
            ready: Queue[bytes] = Queue()
            reader = Thread(target=lambda: ready.put(stdout.read(1)), daemon=True)
            reader.start()
            try:
                assert ready.get(timeout=3) == b"1"
                assert observer.has_interest()
                assert not observer.try_acquire()

                child.stdin.write(b"1")
                child.stdin.flush()
                assert child.wait(timeout=3) == 41
            finally:
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=3)
                reader.join(timeout=3)

        assert not observer.has_interest()
        assert observer.try_acquire()
    finally:
        observer.close()

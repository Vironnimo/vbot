"""Installation lifecycle shared by every local engine setup.

A :class:`LocalSetup` is one server-owned, fixed-recipe installation: clients
can start it and read its status, but never pass packages, paths or commands.
It owns the state machine (``missing``/``installing``/``ready``/``failed``/
``restart_required``), the coarse phase and optional byte progress the WebUI
shows, locks for the affected model and environment directories, the completion receipt
(``verified.json``) and the subprocess runner that hides package-manager
output. Subclasses supply the installation body and their environment check;
:meth:`LocalSetup._install_recipe` creates a uv-managed child environment from
the setup's ``[tool.vbot.*]`` recipe in ``pyproject.toml``.

Every managed environment requires one Python ``major.minor``: the one its
recipe names, else the server's own, so it follows vBot's Python without a
pin of its own. An environment based on another Python reports
``python_changed`` and is created again by the next installation.

A setup may also own one pinned model (:mod:`core.utils.model_files`):
its files live in ``<models_dir>/<name>/<revision>`` with their own receipt,
the setup is available only once both the environment and the model are,
and :meth:`LocalSetup._fetch_model` reports the model download in bytes.

Packaged releases never install into their own runtime: managed environments
live in the data directory, and the uv bootstrap only reaches the server
interpreter of a development checkout.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import threading
import tomllib
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any
from weakref import WeakValueDictionary

from core.utils.file_status import exists_strict, is_dir_strict, is_file_strict
from core.utils.logging import get_logger
from core.utils.model_files import (
    ModelFilesCancelledError,
    ModelFilesError,
    PinnedModel,
    fetch_model_files,
)
from core.utils.workers import (
    BoundedWorkerPool,
    OwnerWorkerPools,
    cancel_and_wait,
    finish_despite_cancel,
    settle_before_cancelling,
)

_LOGGER = get_logger("local_engines.setup")
_SETUP_WORKERS = OwnerWorkerPools[Path](name="local-setup", max_workers=1)
_STATUS_WORKERS = OwnerWorkerPools[Path](name="local-setup-status", max_workers=1)
_INSTALL_LOCKS: WeakValueDictionary[tuple[asyncio.AbstractEventLoop, Path], asyncio.Lock] = (
    WeakValueDictionary()
)


def _install_lock_for(directory: Path) -> asyncio.Lock:
    key = (asyncio.get_running_loop(), directory.absolute())
    return _INSTALL_LOCKS.setdefault(key, asyncio.Lock())


# The optional extra that brings uv to a development checkout's server interpreter.
UV_BOOTSTRAP_EXTRA = "local-tts"
# Longest one package-manager or verification command may run. Model
# downloads have no overall limit: their network reads time out instead.
SETUP_TIMEOUT_S = 3600
# The Python an environment requires when its recipe names none.
SERVER_PYTHON = f"{sys.version_info.major}.{sys.version_info.minor}"
# Runs the uv executable the server's Python provides, as ``python -m uv`` does,
# but without naming that interpreter as uv's parent: uv prefers its parent over
# ``--managed-python`` when the versions match, and an environment based on the
# server's interpreter would depend on this release's runtime (or on a development
# checkout's Python) instead of a uv-managed Python.
_UV = "import subprocess, sys, uv; sys.exit(subprocess.call([uv.find_uv_bin(), *sys.argv[1:]]))"


class _SetupInspectionError(Exception):
    """Setup cannot safely change the existing environment or pinned model."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _repair_needed(error: str) -> bool:
    # Each inspection must succeed. A transient failure must not authorize
    # repair just because a later read might succeed.
    if error in {"environment_unreadable", "setup_unavailable"}:
        raise _SetupInspectionError(error)
    return bool(error)


class LocalSetup:
    """One fixed-recipe installation with a status the WebUI can poll."""

    def __init__(
        self,
        *,
        name: str,
        directory: Path | None,
        recipe: Sequence[str] = (),
        subject: str = "Local engine",
        logger: Any = None,
        model: PinnedModel | None = None,
        models_dir: Path | None = None,
    ) -> None:
        self.directory = directory
        # Where this setup's recipe lives below ``[tool.vbot]``; empty for none.
        self._recipe_section = tuple(recipe)
        self._required_python: str | None = None
        self.model = model
        # Without a models directory a pinned model cannot be installed.
        self.model_directory = (
            models_dir / name / model.revision if model is not None and models_dir else None
        )
        self._name = name
        self._subject = subject
        self._logger = logger or _LOGGER
        self._install_lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None
        self._process: asyncio.subprocess.Process | None = None
        self._state = "idle"
        self._phase = "checking"
        self._error = ""
        self._progress: tuple[int, int] | None = None
        self._closed = False
        self._cancelled = False
        self._reported_unavailability = ""

    @property
    def blocks_execution(self) -> bool:
        return self._state in {"installing", "restart_required", "failed"}

    @property
    def _environment_workers(self) -> BoundedWorkerPool:
        return _SETUP_WORKERS.for_owner(self.directory or Path(sys.prefix))

    @property
    def _model_root(self) -> Path:
        if self.model_directory is not None:
            return self.model_directory.parent
        return self.directory or Path(sys.prefix)

    @property
    def _model_workers(self) -> BoundedWorkerPool:
        return _SETUP_WORKERS.for_owner(self._model_root)

    async def read_probe[T](self, function: Callable[..., T], *args: Any) -> T:
        """Inspect this target off-loop, allowing a disconnected reader to leave."""
        workers = _STATUS_WORKERS.for_owner(self._model_root)
        future = await workers.submit_guarded(None, function, *args)
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            future.add_done_callback(lambda done: None if done.cancelled() else done.exception())
            raise

    async def read_status(self) -> dict[str, Any]:
        """Read ready/missing receipts off-loop; live installation progress is in memory."""
        return await self._read_while_idle(self.status) or self.status()

    async def _read_while_idle[T](self, inspect: Callable[[], T]) -> T | None:
        while self._state in {"idle", "ready"}:
            state, job = self._state, self._task
            result = await self.read_probe(inspect)
            if state == self._state and job is self._task:
                return result
        return None

    def status(self, *, log_unavailable: bool = False) -> dict[str, Any]:
        """Return ``{state, phase, error}`` plus ``progress`` while bytes are counted."""
        # A Settings worker may read status while the Event Loop advances the install.
        state, phase, error, progress = self._state, self._phase, self._error, self._progress
        if state in {"idle", "ready"}:
            error = self._availability_error()
            if error == "python_missing":
                # Status also diagnoses whether this release can supply the
                # recipe. Installation handles a missing interpreter first.
                try:
                    self._python_version()
                except OSError, ValueError, KeyError, StopIteration:
                    error = "setup_unavailable"
            state = "missing" if error else "ready"
        if log_unavailable:
            reason = error or (state if self.blocks_execution else "")
            if reason and reason != self._reported_unavailability:
                self._logger.warning(
                    f"{self._subject} unavailable (engine=%s, reason=%s, environment=%s)",
                    self._name,
                    reason,
                    self.directory or "server",
                )
            elif not reason and self._reported_unavailability:
                self._logger.info(f"{self._subject} available again (engine=%s)", self._name)
            self._reported_unavailability = reason
        status: dict[str, Any] = {"state": state, "phase": phase, "error": error}
        if state == "installing" and progress is not None:
            completed, total = progress
            status["progress"] = {"completed": completed, "total": total}
        return status

    def activity(self) -> dict[str, Any] | None:
        """This installation as background activity, or None when there is nothing to show.

        ``{state: running, phase, progress?}`` while it installs, ``{state:
        completed}`` once an installation in this process finished, ``{state:
        failed, error}`` after a failure and ``{state: action_required, phase:
        restart_required}`` while a restart is due. A cancelled installation
        reports nothing. Reads only in-memory state, so it is cheap to poll.
        """
        if self._state == "installing":
            activity: dict[str, Any] = {"state": "running", "phase": self._phase}
            if self._progress is not None:
                completed, total = self._progress
                activity["progress"] = {"completed": completed, "total": total}
            return activity
        if self._state == "failed":
            return {"state": "failed", "error": self._error}
        if self._state == "restart_required":
            return {"state": "action_required", "phase": "restart_required"}
        if self._state == "ready":
            return {"state": "completed"}
        return None

    @property
    def python(self) -> Path:
        assert self.directory is not None
        return self.directory / ("Scripts/python.exe" if os.name == "nt" else "bin/python")

    def available(self) -> bool:
        return not self.blocks_execution and not self._availability_error()

    def _availability_error(self) -> str:
        """Return a stable reason code while the installation cannot execute."""
        return self._environment_error() or self._model_error()

    def _environment_error(self) -> str:
        """Why the engine's environment cannot run, or ``""``."""
        if self.directory is None:
            return "environment_missing"
        return environment_error(self.directory, self.python, self._python_version)

    async def _environment_needs_repair(self) -> bool:
        return _repair_needed(await self._environment_workers.run(self._environment_error))

    async def _model_needs_repair(self) -> bool:
        return _repair_needed(await self._model_workers.run(self._model_error))

    def _model_error(self) -> str:
        """Why the pinned model is not installed, or ``""`` (also without one)."""
        if self.model is None:
            return ""
        if self.model_directory is None:
            return "model_missing"
        try:
            if not is_file_strict(self.model_directory / "verified.json"):
                return "model_missing"
        except OSError:
            return "environment_unreadable"
        return ""

    def _python_version(self) -> str:
        """The ``major.minor`` the environment's Python must have.

        The recipe's ``python`` when it names one, else the server's. Read once:
        a release's recipes do not change while it runs.
        """
        if self._required_python is None:
            version = self._recipe(self._config()).get("python") if self._recipe_section else None
            self._required_python = str(version or SERVER_PYTHON)
        return self._required_python

    async def _environment_needed(self) -> bool:
        return await self._environment_workers.run(self._reset_invalid_environment)

    def _reset_invalid_environment(self) -> bool:
        """Remove an environment whose Python cannot serve; return whether one must be created.

        Its interpreter is gone, or the environment is based on a Python that no
        longer exists or has the wrong version. Nothing in the environment
        directory outlives its interpreter.
        """
        assert self.directory is not None
        error = self._environment_error()
        _repair_needed(error)
        if error not in {"python_missing", "python_changed"}:
            return False
        try:
            present = exists_strict(self.directory)
        except OSError as exc:
            raise _SetupInspectionError("environment_unreadable") from exc
        if present:
            # A Torch environment holds tens of thousands of files.
            shutil.rmtree(self.directory)
        return True

    async def install(self) -> dict[str, Any]:
        ready = await self._read_while_idle(self.available)
        if self._closed or (self.blocks_execution and self._state != "failed"):
            return await self.read_status()
        if ready:
            return {"state": "ready", "phase": self._phase, "error": ""}
        self._state, self._phase, self._error, self._progress = "installing", "checking", "", None
        self._task = asyncio.create_task(self._install(), name=f"local-setup:{self._name}")
        return self.status()

    async def cancel(self) -> dict[str, Any]:
        """Stop a running installation and wait until it has stopped.

        The setup is then simply not installed: nothing failed, and verified
        model files and partial downloads stay for the next installation.
        """
        task = self._task
        if self._state == "installing" and task is not None and not task.done():
            self._cancelled = True
            try:
                await cancel_and_wait(task)
            finally:
                # A task cancelled before starting never ran its handler. A retry
                # may already have replaced a task which did run its handler.
                if self._task is task and self._state == "installing":
                    if self._closed:
                        self._fail("interrupted")
                    else:
                        self._stopped()
        return await self.read_status()

    def _stopped(self) -> None:
        self._cancelled = False
        self._state, self._phase, self._error = "idle", "checking", ""
        self._logger.info(f"{self._subject} installation cancelled (engine=%s)", self._name)

    async def _install(self) -> None:
        try:
            # Publication also removes superseded revisions under this model's root.
            if self.model_directory is not None:
                self._install_lock = _install_lock_for(self.model_directory.parent)
            async with self._using_lock(self._install_lock):
                await self._run_install()
        except asyncio.CancelledError:
            if self._cancelled and not self._closed:
                self._stopped()
                if (task := asyncio.current_task()) is not None:
                    task.uncancel()
                return
            self._fail("interrupted")
            raise
        finally:
            self._progress = None
            self._cancelled = False

    @asynccontextmanager
    async def _using_lock(self, lock: asyncio.Lock) -> AsyncIterator[None]:
        previous = self._phase
        if lock.locked():
            self._phase = "queued"
        async with lock:
            self._phase = previous
            yield

    @asynccontextmanager
    async def _using_environment(self, directory: Path) -> AsyncIterator[None]:
        async with self._using_lock(_install_lock_for(directory)):
            yield

    async def _run_install(self) -> None:
        try:
            # The model lock is held. Even a missing environment must not
            # trigger package changes for a model we cannot inspect.
            if self.model is not None:
                await self._model_needs_repair()
            await self._perform()
        except _SetupInspectionError as error:
            self._fail(error.code)
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            self._fail("timeout")
        except OSError, ValueError, KeyError, StopIteration:
            self._fail("setup_unavailable")
        except Exception:
            self._fail("install_failed")

    async def _perform(self) -> None:
        """Install, verify and leave the state ``ready``, ``restart_required`` or failed."""
        raise NotImplementedError

    async def _fetch_model(self) -> bool:
        """Fetch the pinned model's files with byte progress; False after a reported failure.

        Removes the model's receipt first; the caller verifies what it needs
        and then publishes the model with :meth:`_publish_model`.
        """
        assert self.model is not None
        if self.model_directory is None:
            self._fail("setup_unavailable")
            return False
        model, directory = self.model, self.model_directory
        total = model.download_bytes
        self._phase = "downloading"
        self._progress = (0, total)

        def progress(completed: int) -> None:
            self._progress = (min(completed, total), total)

        cancelled = threading.Event()

        def fetch() -> None:
            # Environment setup can take a long time since the initial check.
            _repair_needed(self._model_error())
            (directory / "verified.json").unlink(missing_ok=True)
            try:
                # Earlier revisions supply the files a newer one did not change.
                earlier = [
                    entry
                    for entry in directory.parent.iterdir()
                    if entry.is_dir() and entry != directory
                ]
            except OSError:
                earlier = []
            fetch_model_files(
                model, directory, progress=progress, cancelled=cancelled, reuse=earlier
            )

        work = asyncio.create_task(_SETUP_WORKERS.for_owner(directory.parent).run(fetch))
        try:
            await asyncio.shield(work)
        except asyncio.CancelledError:
            # The thread stops within one chunk; its files stay for a retry.
            cancelled.set()
            await finish_despite_cancel(self._settle_download(work))
            raise
        except ModelFilesCancelledError:
            self._fail("interrupted")
            return False
        except ModelFilesError as error:
            self._fail(error.code)
            return False
        return True

    async def _settle_download(self, work: asyncio.Task[None]) -> None:
        """Join a cancelled download; late failures cannot replace cancellation."""
        try:
            await work
        except ModelFilesCancelledError:
            pass
        except ModelFilesError as error:
            self._logger.warning(
                "Local model download failed after cancellation (engine=%s code=%s)",
                self._name,
                error.code,
            )
        except Exception as error:
            self._logger.error(
                "Local model download failed after cancellation (engine=%s error=%s)",
                self._name,
                type(error).__name__,
                exc_info=error,
            )

    async def _publish_model(self) -> None:
        """Remove revisions this release no longer pins, then write the model's receipt.

        A cancelled installation still finishes the removal but writes no
        receipt, so the model reads ``model_missing`` like any cancelled one.
        """
        assert self.model is not None and self.model_directory is not None
        current = self.model_directory

        def remove_superseded() -> None:
            # A superseded revision may hold gigabytes of model files.
            for entry in current.parent.iterdir():
                if entry.is_dir() and entry != current:
                    shutil.rmtree(entry, ignore_errors=True)

        workers = _SETUP_WORKERS.for_owner(current.parent)
        await workers.run(remove_superseded)
        receipt = {"repo": self.model.repo, "revision": self.model.revision}
        marker = current / "verified.json"
        try:
            await workers.run(self._write_marker, marker, json.dumps(receipt) + "\n")
        except asyncio.CancelledError:
            # The write may have committed before its worker observed cancellation.
            await finish_despite_cancel(workers.run(marker.unlink, missing_ok=True))
            raise

    def _recipe(self, config: Mapping[str, Any]) -> Mapping[str, Any]:
        """This setup's recipe in *config*, the parsed ``pyproject.toml``."""
        recipe: Mapping[str, Any] = config["tool"]["vbot"]
        for key in self._recipe_section:
            recipe = recipe[key]
        return recipe

    def _config(self) -> dict[str, Any]:
        """Read this release's ``pyproject.toml``, the only source of recipes."""
        source = Path(__file__).resolve()
        project = source.parents[2] / "pyproject.toml"
        if not project.is_file():
            project = next(
                parent / "app" / "pyproject.toml"
                for parent in source.parents
                if (parent / "release.json").is_file()
                and (parent / "app" / "pyproject.toml").is_file()
            )
        return tomllib.loads(project.read_text(encoding="utf-8"))

    def _begin_environment_install(self) -> dict[str, Any]:
        assert self.directory is not None
        _repair_needed(self._environment_error())
        (self.directory / "verified.json").unlink(missing_ok=True)
        return self._config()

    async def _install_recipe(self) -> str | None:
        """Create or update this setup's uv-managed environment from its fixed recipe.

        The recipe lists exact ``packages`` and optionally the ``python``
        version (else the server's, :meth:`_python_version`), a ``torch``
        version (installed first, for CUDA when a GPU is present) and a pinned
        ``source`` archive that replaces ``source-package``. An environment
        based on another Python is created again. The receipt is removed
        before changing packages; the caller verifies and writes it.
        Returns the device the packages target, or ``None`` after a
        reported failure.
        """
        assert self.directory is not None
        workers = self._environment_workers
        config = await workers.run(self._begin_environment_install)
        recipe = self._recipe(config)
        bootstrap = config["project"]["optional-dependencies"][UV_BOOTSTRAP_EXTRA]
        # Packaged roles ship uv. Development checkouts retain their existing
        # fixed bootstrap recipe, while immutable packaged roles are untouched.
        if not await workers.run(self._packaged):
            async with self._using_environment(Path(sys.prefix)):
                if await self._pip(bootstrap) != 0:
                    self._fail("install_failed")
                    return None
        uv = [sys.executable, "-c", _UV]
        self._phase = "python"
        if (
            await self._environment_needed()
            and await self._command(
                [
                    *uv,
                    "venv",
                    "--python",
                    await workers.run(self._python_version),
                    "--managed-python",
                    str(self.directory),
                ]
            )
            != 0
        ):
            self._fail("install_failed")
            return None
        pip = [*uv, "pip", "install", "--python", str(self.python)]
        device = "cpu"
        if version := recipe.get("torch"):
            gpu_tool = await workers.run(shutil.which, "nvidia-smi")
            use_cuda = bool(gpu_tool) and await self._command([str(gpu_tool), "-L"]) == 0
            device = "cuda" if use_cuda else "cpu"
            self._phase = "gpu" if use_cuda else "downloading"
            index = "cu126" if version == "2.6.0" else "cu128"
            index = f"https://download.pytorch.org/whl/{index if use_cuda else 'cpu'}"
            if sys.platform == "darwin":
                index = "https://pypi.org/simple"
            if (
                await self._command(
                    [
                        *pip,
                        "--only-binary=:all:",
                        f"torch=={version}",
                        f"torchaudio=={version}",
                        "--index-url",
                        index,
                    ],
                    progress=True,
                )
                != 0
            ):
                self._fail("install_failed")
                return None
        self._phase = "installing"
        source = recipe.get("source")
        # A previous setup may have installed the pinned source with the same
        # version as PyPI. Resolve dependency metadata from PyPI again before
        # restoring that source; its metadata may contain transitive Git URLs.
        reinstall = ["--reinstall-package", recipe["source-package"]] if source else []
        if (
            await self._command(
                [*pip, "--only-binary=:all:", *reinstall, *recipe["packages"]], progress=True
            )
            != 0
        ):
            self._fail("install_failed")
            return None
        if (
            source
            and await self._command(
                [*pip, "--no-deps", "--reinstall-package", recipe["source-package"], source]
            )
            != 0
        ):
            self._fail("install_failed")
            return None
        self._phase = "verifying"
        return device

    def _packaged(self) -> bool:
        return any(
            (parent / "release.json").is_file() for parent in Path(__file__).resolve().parents
        )

    def _write_marker(self, marker: Path, content: str = "{}\n") -> None:
        write_receipt(marker, content)

    def _fail(self, code: str) -> None:
        self._state, self._error = "failed", code
        self._logger.warning(f"{self._subject} installation failed (reason=%s)", code)

    async def _pip(self, arguments: Sequence[str]) -> int:
        return await self._command(
            [
                sys.executable,
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                "--no-input",
                "--progress-bar",
                "off",
                "--only-binary=:all:",
                *arguments,
            ],
            progress=True,
        )

    async def _command(
        self,
        arguments: Sequence[str],
        *,
        progress: bool = False,
        environment: dict[str, str] | None = None,
        on_line: Callable[[bytes], None] | None = None,
    ) -> int:
        """Run one fixed command; *on_line* sees every output line, nobody else does."""
        from core.utils.processes import kill_process_tree_async, subprocess_creation_flags

        process = await asyncio.create_subprocess_exec(
            *arguments,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            creationflags=subprocess_creation_flags(),
            start_new_session=os.name != "nt",
            env=environment
            or {
                **os.environ,
                "PYTHONUTF8": "1",
                "PIP_NO_INPUT": "1",
                "PYTHONDONTWRITEBYTECODE": "1",
            },
        )
        self._process = process
        command_cancelled = False
        try:
            assert process.stdout is not None
            async with asyncio.timeout(SETUP_TIMEOUT_S):
                while line := await process.stdout.readline():
                    # Never expose package-manager output: custom indexes can carry
                    # credentials. Surface only fixed, translated phase identifiers.
                    if progress and line.startswith(b"Installing collected packages"):
                        self._phase = "installing"
                    elif progress and line.startswith(b"Downloading"):
                        self._phase = "downloading"
                    if on_line is not None:
                        on_line(line)
                return await process.wait()
        except asyncio.CancelledError:
            command_cancelled = True
            raise
        finally:

            async def drain_output() -> None:
                assert process.stdout is not None
                while await process.stdout.read(64 * 1024):
                    pass

            async def reap() -> None:
                try:
                    if process.returncode is None:
                        try:
                            with suppress(ProcessLookupError):
                                await kill_process_tree_async(process)
                        finally:
                            # Even a failed native termination must not abandon
                            # the child or admit another installer while it runs.
                            # A full output pipe can keep wait() pending after exit.
                            draining = asyncio.create_task(drain_output())
                            try:
                                await process.wait()
                            finally:
                                await cancel_and_wait(draining)
                finally:
                    self._process = None

            # A second cancel or shutdown must not release the install lock
            # while this command's process tree is still being terminated.
            try:
                await settle_before_cancelling(reap())
            except Exception as error:
                if not command_cancelled:
                    raise
                self._logger.error(
                    "Local setup command cleanup failed after cancellation (engine=%s error=%s)",
                    self._name,
                    type(error).__name__,
                    exc_info=error,
                )

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._task is not None and not self._task.done():
            self._task.cancel()
        # The task's finally block owns the process tree and reaping. Killing
        # only a Windows venv launcher would orphan its Python/uv children.

    async def aclose(self) -> None:
        self.close()
        if self._task is not None:
            try:
                await cancel_and_wait(self._task)
            finally:
                if self._state == "installing":
                    self._fail("interrupted")


def environment_error(
    directory: Path, python: Path, python_version: str | Callable[[], str]
) -> str:
    """Return why the managed environment in *directory* cannot run, or ``""``.

    The environment's ``pyvenv.cfg`` names the Python it is based on: when that
    Python is gone (``python_missing``) or its ``major.minor`` differs from the
    required *python_version* (``python_changed``), the environment must be
    created again.
    What cannot be read is ``environment_unreadable``, never missing: a missing
    Python lets setup delete the environment. Resolve the recipe's version
    lazily so a broken recipe cannot hide an inaccessible installation.
    """
    try:
        # Inspect every entry before allowing a rebuild. A missing interpreter
        # must not hide an unreadable base or receipt in the same tree.
        has_python = is_file_strict(python)
        verified = is_file_strict(directory / "verified.json")
        base = _environment_base(directory)
        if base is not None and not is_dir_strict(base[0]):
            return "python_missing"
        if not has_python:
            return "python_missing"
    except OSError:
        return "environment_unreadable"
    try:
        required = python_version() if callable(python_version) else python_version
    except OSError, ValueError, KeyError, StopIteration:
        return "setup_unavailable"
    if base is not None and base[1] != required:
        return "python_changed"
    # This receipt proves that setup finished, not that the installed
    # packages or application source are identical to today's recipe.
    # Updates must not revoke a completed setup based on text or hashes.
    return "" if verified else "setup_incomplete"


def _environment_base(directory: Path) -> tuple[Path, str] | None:
    """Return the base Python's directory and ``major.minor`` from ``pyvenv.cfg``."""
    config = directory / "pyvenv.cfg"
    if not is_file_strict(config):
        return None
    values: dict[str, str] = {}
    for line in config.read_text(encoding="utf-8", errors="replace").splitlines():
        key, separator, value = line.partition("=")
        if separator:
            values[key.strip().lower()] = value.strip()
    home = values.get("home")
    if not home:
        return None
    version = ".".join(values.get("version_info", values.get("version", "")).split(".")[:2])
    return Path(home), version


def write_receipt(marker: Path, content: str = "{}\n") -> None:
    """Atomically publish a completion receipt."""
    temporary = marker.with_suffix(".tmp")
    temporary.write_text(content, encoding="utf-8")
    os.replace(temporary, marker)

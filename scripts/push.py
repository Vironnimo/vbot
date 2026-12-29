#!/usr/bin/env python
"""Check main completely and push it to origin only when every check passes.

The commit ``main`` points to is checked out detached in a private checkout under
``.worktrees``, apart from every working tree, so uncommitted work cannot change
the result. There, in this order: whether this Python runs the SQLite the packages
bundle, Ruff format check and lint, mypy for Windows and Linux as the commit hook
runs it, the complete pytest suite on every core of the machine's test core pool,
and the WebUI's format check, lint, Vitest and build.
On Windows the complete pytest suite also runs on Linux in WSL, in four sequential shards
inside a 3 GiB memory limit, alongside the WebUI checks
(``scripts/linux/push_tests.sh``); without WSL and a systemd user manager it fails.
Independent steps still run after a failure. Backend tests that fail run once more
alone for diagnosis; a passing retry never clears the original failure.

Only when every step passed is exactly the checked commit pushed to origin's main,
as a fast-forward; the push never forces. When origin's main has commits the local
main lacks, nothing is pushed. ``--no-push`` runs the checks only. ``--hotfix``
pushes main without any check, for a hotfix release (release workflow -> Hotfix
release); the commit hook checked its files, and its main-build CI runs the rest.

The checkout gets its dependencies as ``scripts/worktree.py`` seeds a new worktree:
the primary checkout's WebUI packages when they match the commit's lock (``npm ci``
otherwise), its search engine and its type checker cache. It is removed when the
run ends, however it ends; a later run or worktree command removes the checkout of
a run that was killed. The complete output of every step goes to a log under the
git directory, whose path the report prints.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple, TextIO

# Direct execution loads helper modules from this checkout.
_checkout_root = Path(__file__).resolve().parents[1]
if sys.path[:1] != [str(_checkout_root)]:
    sys.path.insert(0, str(_checkout_root))

from cli.application.runtime_sqlite import interpreter_problem  # noqa: E402
from core.utils.atomic import atomic_write_text  # noqa: E402
from core.utils.file_lock import acquire_file_lock  # noqa: E402
from scripts import commit_check  # noqa: E402
from scripts._worktree_context import WorktreeContext  # noqa: E402
from scripts._worktree_lock import _held_file_lock  # noqa: E402
from scripts._worktree_removal import PUSH_DIR_PREFIX, WorktreeRemoval  # noqa: E402
from scripts._worktree_seed import (  # noqa: E402
    seed_native_resources,
    seed_type_check_cache,
    seed_webui_packages,
)
from scripts.test_dependencies import environment_python  # noqa: E402

_worktrees = WorktreeRemoval(WorktreeContext.from_checkout(_checkout_root))

REMOTE = "origin"
BRANCH = "main"
LOG_DIR_NAME = "vbot-push-logs"
LOGS_KEPT = 10
_PUSH_LOG = re.compile(r"push-[0-9]{8}-[0-9]{6}-[0-9a-f]{12}-[A-Za-z0-9_-]+\.log")
# Lines of a failed step's output the report shows; the log holds all of them.
SHOWN_LINES = 30
PYTEST_SUMMARY_PATTERN = re.compile(
    r"^(?:FAILED |ERROR |Interrupted: |=*\s*\d+ (?:failed|passed|errors?)\b)"
)
WORKFLOW = ".vorch/workflows/push-workflow.md"
# Run by bash in WSL with the checked commit as a tar on stdin: unpack it into the
# cache's checkout under the cache's lock, then run the suite there. No quotes, so
# Windows command line quoting cannot change it.
WSL_BOOTSTRAP = (
    "set -e; cache=$HOME/.cache/vbot-push; mkdir -p $cache; exec 9>$cache/lock; flock 9; "
    "rm -rf $cache/checkout; mkdir $cache/checkout; tar -x -C $cache/checkout; "
    "exec bash $cache/checkout/scripts/linux/push_tests.sh $cache/checkout"
)
# Include setup, every worker and their file cache in one budget. At 3 GiB
# kill the whole scope so a retry cannot hide an OOM. No global WSL limit.
WSL_SCOPE = (
    "systemd-run",
    "--user",
    "--scope",
    "--quiet",
    "--property=MemoryHigh=2560M",
    "--property=MemoryMax=3G",
    "--property=MemorySwapMax=0",
    "--property=OOMPolicy=kill",
)
# Allow a late user bus, then prove the same scope can actually start.
# Keep the probe independent of the checkout, test cache and its lock.
WSL_START_ATTEMPTS = 3
WSL_START_TIMEOUT = 45
WSL_IDLE_SECONDS = 25
WSL_READY = "vbot-push-scope-ready"
WSL_USER_READY = (
    "if [[ ! -d /run/systemd/system && $(</proc/1/comm) != systemd ]] "
    "|| ! command -v systemd-run >/dev/null; then "
    "echo linux tests: WSL 2 with systemd and systemd-run is required; exit 78; fi; "
    "for attempt in {1..5}; do "
    "systemctl --user show --property=Version >/dev/null 2>&1 && break; sleep 1; done; "
    f"{' '.join(WSL_SCOPE)} echo {WSL_READY} && exit 0; "
    "systemctl show user@$UID.service --property=ActiveState,SubState,Result; exit 1"
)
FLAKY_PREFIX = "flaky: "


class Step(NamedTuple):
    """One check's outcome: *details* shows what failed, *note* adds diagnostic evidence."""

    label: str
    passed: bool
    seconds: float
    details: str = ""
    note: str = ""


def _git(root: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(root), *arguments],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def _run(
    command: list[str], cwd: Path, *, timeout: float | None = None
) -> subprocess.CompletedProcess[str]:
    """Run *command* with its output and errors in order in ``stdout``."""
    environment = {**os.environ, "NO_COLOR": "1"}
    # A local -k filter, --collect-only or a CI shard can all exit successfully
    # without running the complete suite. Keep retries independent of them too.
    environment.pop("PYTEST_ADDOPTS", None)
    environment.pop("VBOT_TEST_SHARD", None)
    executable = Path(command[0])
    virtualenv = executable.parent.parent
    if executable.is_absolute() and (virtualenv / "pyvenv.cfg").is_file():
        # Child commands resolved through PATH must use the checked environment too.
        environment["VIRTUAL_ENV"] = str(virtualenv)
        environment["PATH"] = str(executable.parent) + os.pathsep + environment.get("PATH", "")
    try:
        return subprocess.run(
            command,
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=environment,
            timeout=timeout,
            check=False,
        )
    except OSError as exc:
        return subprocess.CompletedProcess(command, 127, str(exc))


def _excerpt(output: str, keep: Callable[[str], bool] | None = None) -> str:
    """Return the lines of *output* that *keep* selects (else all), at most ``SHOWN_LINES``."""
    lines = [line for line in output.splitlines() if line.strip()]
    if keep is not None:
        lines = [line for line in lines if keep(line)] or lines
    if len(lines) > SHOWN_LINES:
        hidden = len(lines) - SHOWN_LINES
        lines = [f"... {hidden} more lines in the log", *lines[-SHOWN_LINES:]]
    return "\n".join(lines)


def _log(log: TextIO, label: str, command: list[str], code: int, seconds: float, out: str) -> None:
    log.write(f"===== {label}: {' '.join(command)} (exit {code}, {seconds:.1f}s)\n{out}\n\n")
    log.flush()


def _command_step(
    label: str,
    command: list[str],
    cwd: Path,
    log: TextIO,
    keep: Callable[[str], bool] | None = None,
) -> Step:
    start = time.monotonic()
    result = _run(command, cwd)
    seconds = time.monotonic() - start
    _log(log, label, command, result.returncode, seconds, result.stdout)
    if result.returncode == 0:
        return Step(label, True, seconds)
    return Step(label, False, seconds, _excerpt(result.stdout, keep))


def _type_check_steps(checkout: Path, log: TextIO, python: str) -> list[Step]:
    """Run mypy for every platform as the commit hook does; every error blocks."""
    start = time.monotonic()
    targets = commit_check.mypy_targets(checkout, [])
    results = commit_check.check_types(checkout, targets, set(), set(), interpreter=python)
    seconds = time.monotonic() - start
    steps = []
    for result in results:
        log.write(f"===== {result.label}: {result.status} ({seconds:.1f}s)\n{result.details}\n\n")
        details = _excerpt(result.details) if result.blocking else ""
        steps.append(Step(result.label, not result.blocking, seconds, details))
    log.flush()
    return steps


def _last_failed(checkout: Path) -> set[str]:
    """Return the tests pytest's cache in *checkout* records as failed in its last run."""
    record = checkout / ".pytest_cache" / "v" / "cache" / "lastfailed"
    try:
        failed = json.loads(record.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return set()
    return set(failed) if isinstance(failed, dict) else set()


def _pytest_step(checkout: Path, log: TextIO, python: str) -> Step:
    """Run the complete suite; retry failures only to help diagnose them."""
    from tests import cpu_pool

    def summary(line: str) -> bool:
        return PYTEST_SUMMARY_PATTERN.match(line) is not None

    options = ["-rfE", "-q", "--no-header"]
    # The pool hands the run every core once the runs before it are done.
    complete = [python, "-m", "pytest", "-n", str(cpu_pool.pool_size()), *options]
    print(
        "running the complete pytest suite (first waits for the test cores other runs "
        "hold; no output until done)...",
        flush=True,
    )
    start = time.monotonic()
    result = _run(complete, checkout)
    _log(log, "pytest", complete, result.returncode, time.monotonic() - start, result.stdout)
    if result.returncode == 0:
        return Step("pytest", True, time.monotonic() - start)
    failed = _last_failed(checkout)
    if result.returncode != 1 or not failed:
        return Step("pytest", False, time.monotonic() - start, _excerpt(result.stdout, summary))

    alone = [python, "-m", "pytest", "--last-failed", "--last-failed-no-failures"]
    alone += ["none", "-n", "0", *options]
    rerun_start = time.monotonic()
    rerun = _run(alone, checkout)
    _log(log, "pytest rerun", alone, rerun.returncode, time.monotonic() - rerun_start, rerun.stdout)
    seconds = time.monotonic() - start
    flaky = sorted(failed - _last_failed(checkout)) if rerun.returncode in (0, 1) else []
    note = ""
    if flaky:
        note = "failed in the suite, passed on isolated retry (still blocking):\n" + "\n".join(
            flaky
        )
    details = _excerpt(result.stdout, summary)
    if rerun.returncode:
        details += "\nIsolated retry:\n" + _excerpt(rerun.stdout, summary)
    return Step("pytest", False, seconds, details, note)


def _prepare_wsl_scope(wsl: str, checkout: Path, log: TextIO) -> str | None:
    """Retry only the cold start. Never replay a test run or touch another session."""
    command = [wsl, "--exec", "bash", "-c", WSL_USER_READY]
    for attempt in range(1, WSL_START_ATTEMPTS + 1):
        if attempt > 1:
            # WSL can remember a failed login for this distribution's lifetime.
            # Wait on Windows so an idle distribution can exit on its own.
            print(
                f"WSL user scope unavailable, retrying in {WSL_IDLE_SECONDS}s "
                f"({attempt}/{WSL_START_ATTEMPTS})...",
                flush=True,
            )
            time.sleep(WSL_IDLE_SECONDS)
        start = time.monotonic()
        try:
            probe = _run(command, checkout, timeout=WSL_START_TIMEOUT)
        except subprocess.TimeoutExpired:
            probe = subprocess.CompletedProcess(
                command, 124, f"WSL startup timed out after {WSL_START_TIMEOUT}s"
            )
        output = probe.stdout.replace("\x00", "")
        seconds = time.monotonic() - start
        _log(log, f"WSL startup {attempt}", command, probe.returncode, seconds, output)
        if probe.returncode == 0 and WSL_READY in output.splitlines():
            return None
        if probe.returncode in (78, 127):
            return _excerpt(output)
    return (
        f"linux tests: WSL systemd user scope failed after {WSL_START_ATTEMPTS} attempts. "
        "Check `systemctl --user status` and `systemctl status user@$UID.service` in WSL.\n"
        + _excerpt(output)
    )


def _linux_pytest_step(checkout: Path, log: TextIO) -> Step:
    """Run the complete suite of *checkout*'s commit on Linux in WSL."""
    label = "linux pytest"
    start = time.monotonic()
    wsl = shutil.which("wsl.exe")
    if wsl is None:
        return Step(
            label,
            False,
            0.0,
            "WSL is not installed; the Linux tests need it. Install a distribution with "
            "python3, its venv module and systemd (`wsl --install -d Ubuntu`) and run again.",
        )
    with tempfile.TemporaryDirectory() as temporary:
        archive = Path(temporary) / "commit.tar"
        packed = _git(checkout, "archive", "--format=tar", "-o", str(archive), "HEAD")
        if packed.returncode != 0:
            return Step(label, False, 0.0, f"git archive failed: {packed.stderr.strip()}")
        problem = _prepare_wsl_scope(wsl, checkout, log)
        if problem is not None:
            return Step(label, False, time.monotonic() - start, problem)
        command = [wsl, "--exec", *WSL_SCOPE, "bash", "-c", WSL_BOOTSTRAP]
        with archive.open("rb") as stdin:
            try:
                result = subprocess.run(
                    command,
                    stdin=stdin,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    check=False,
                )
            except OSError as exc:
                result = subprocess.CompletedProcess(command, 127, str(exc).encode())
    # wsl.exe writes its own messages in UTF-16, the Linux side UTF-8.
    output = result.stdout.decode("utf-8", errors="replace").replace("\x00", "")
    seconds = time.monotonic() - start
    _log(log, label, command, result.returncode, seconds, output)
    flaky = [
        line[len(FLAKY_PREFIX) :] for line in output.splitlines() if line.startswith(FLAKY_PREFIX)
    ]
    note = ""
    if flaky:
        note = "failed in the suite, passed on isolated retry (still blocking):\n" + "\n".join(
            flaky
        )
    if result.returncode == 0 and not flaky:
        return Step(label, True, seconds, note=note)

    def summary(line: str) -> bool:
        return line.startswith("linux tests: ") or PYTEST_SUMMARY_PATTERN.match(line) is not None

    return Step(label, False, seconds, _excerpt(output, summary), note)


def _provide_webui_packages(checkout: Path, log: TextIO) -> Step | None:
    """Give *checkout* packages matching its lock; return the failed install, or None."""
    if seed_webui_packages(_worktrees.context.project_root, checkout):
        return None
    print(
        "installing the webui dependencies: the primary checkout's differ from this "
        "commit's lock (npm ci, no output until done)...",
        flush=True,
    )
    npm = shutil.which("npm") or "npm"
    install = _command_step("webui deps", [npm, "ci"], checkout / "webui", log)
    if install.passed:
        return None
    return install._replace(details=install.details + "\nThe WebUI checks did not run.")


def run_checks(checkout: Path, log: TextIO) -> list[Step]:
    """Prepare *checkout* and run every check there; print each verdict as it comes."""
    steps: list[Step] = []

    def record(*done: Step) -> None:
        for step in done:
            steps.append(step)
            verdict = "PASS" if step.passed else "FAIL"
            print(f"  {step.label:<14}{verdict}  {step.seconds:6.1f}s", flush=True)

    # The isolated environment uses this base interpreter's SQLite, which must
    # match installations. Its Python packages come only from the checked locks.
    problem = interpreter_problem(checkout)
    record(Step("sqlite", problem is None, 0.0, problem or ""))
    print("preparing the checkout (copies dependencies, no output until done)...", flush=True)
    seed_type_check_cache(_worktrees.context.project_root, checkout)
    seed_native_resources(_worktrees.context.project_root, checkout)
    environment = checkout / ".venv"
    dependencies = _command_step(
        "backend deps",
        [
            sys.executable,
            "scripts/test_dependencies.py",
            "install",
            "--environment",
            str(environment),
        ],
        checkout,
        log,
    )
    record(dependencies)
    python = str(environment_python(environment))
    packages = _provide_webui_packages(checkout, log)
    if packages is not None:
        record(packages)

    if dependencies.passed:
        for label, module in (
            ("search engine", "cli.search_runtime"),
            ("Himalaya CLI", "cli.himalaya_runtime"),
        ):
            result = _command_step(label, [python, "-m", module], checkout, log)
            if not result.passed:
                record(result)
        ruff = [python, "-m", "ruff"]
        record(_command_step("ruff format", [*ruff, "format", "--check", "."], checkout, log))
        lint = [*ruff, "check", "--output-format", "concise", "."]
        record(_command_step("ruff check", lint, checkout, log))
        record(*_type_check_steps(checkout, log, python))
        record(_pytest_step(checkout, log, python))
    with ThreadPoolExecutor(max_workers=1) as background:
        linux: Future[Step] | None = None
        # The Linux step logs into its own buffer, copied to the log once it is done.
        linux_log = io.StringIO()
        if sys.platform == "win32":
            print(
                "running the complete pytest suite on Linux in WSL alongside the webui "
                "checks (no output until done)...",
                flush=True,
            )
            linux = background.submit(_linux_pytest_step, checkout, linux_log)
        if packages is None:
            webui = checkout / "webui"
            npm = shutil.which("npm") or "npm"
            npx = shutil.which("npx") or "npx"
            record(_command_step("webui format", [npm, "run", "format:check"], webui, log))
            record(_command_step("webui lint", [npm, "run", "lint"], webui, log))
            vitest = [npx, "vitest", "run"]
            if linux is not None:
                # Leave capacity for WSL and Vite's transforms. Running a jsdom
                # worker on nearly every logical CPU can time out unrelated tests.
                vitest.append("--maxWorkers=33%")
            record(_command_step("vitest", vitest, webui, log))
            record(_command_step("webui build", [npm, "run", "build"], webui, log))
        if linux is not None:
            record(linux.result())
            log.write(linux_log.getvalue())
            log.flush()
    return steps


def _rotate_logs(current: Path) -> None:
    """Keep the newest finished checks. Called under the directory's rotation lock."""
    directory = current.parent
    observed: dict[str, Path] = {}
    for path in directory.glob("push-*.log"):
        if not _PUSH_LOG.fullmatch(path.name):
            continue
        marker = path.with_suffix(".active")
        try:
            with marker.open("r+b") as lease:
                acquire_file_lock(lease.fileno())
        except FileNotFoundError:
            pass
        except OSError:
            continue  # A live writer or an inaccessible lease keeps the log.
        else:
            # Closing the descriptor above releases a dead or finished run's lease.
            marker.unlink()
        observed[path.name] = path
    # Two closes can have the same filesystem timestamp, or the clock can move.
    # Preserve the order observed under the lock across separate push processes.
    order = directory / "completed"
    try:
        previous = order.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        previous = []
    latest = observed.pop(current.name, None)
    finished = [observed.pop(name) for name in previous if name in observed]
    # These writers ended without recording a finish, e.g. after a process kill.
    finished.extend(
        sorted(observed.values(), key=lambda path: (path.stat().st_mtime_ns, path.name))
    )
    if latest is not None:
        finished.append(latest)
    # Publish before pruning so an interrupted rotation can retry its oldest logs.
    atomic_write_text(order, "".join(f"{path.name}\n" for path in finished))
    for old in finished[:-LOGS_KEPT]:
        try:
            old.unlink()
        except PermissionError:
            # A reader on Windows can still be viewing a completed log. Retry next time.
            print(f"note: could not remove old push log {old}", file=sys.stderr)


@contextmanager
def _push_log(root: Path, commit: str) -> Iterator[tuple[Path, TextIO]]:
    """Claim a unique, readable log and hold its OS lease while checks write it."""
    common = _git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    common.check_returncode()
    directory = Path(common.stdout.strip()) / LOG_DIR_NAME / "checks"
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    lock_path = directory / "rotation.lock"
    with ExitStack() as files:
        with _held_file_lock(lock_path):
            descriptor, name = tempfile.mkstemp(
                dir=directory, prefix=f"push-{stamp}-{commit[:12]}-", suffix=".log"
            )
            log = files.enter_context(os.fdopen(descriptor, "w", encoding="utf-8", newline="\n"))
            path = Path(name)
            lease = files.enter_context(path.with_suffix(".active").open("xb"))
            acquire_file_lock(lease.fileno())
        try:
            yield path, log
        finally:
            with _held_file_lock(lock_path):
                files.close()
                try:
                    _rotate_logs(path)
                except OSError as exc:
                    print(f"note: push log cleanup will retry next time: {exc}", file=sys.stderr)


def _unpushable(root: Path, commit: str) -> str | None:
    """Return why pushing *commit* to origin's main would not fast-forward it, or None.

    Returns an empty reason when origin's main already is *commit*.
    """
    remote = _git(root, "ls-remote", "--exit-code", REMOTE, f"refs/heads/{BRANCH}")
    if remote.returncode == 2:
        return None  # origin has no main yet
    if remote.returncode != 0:
        return f"origin cannot be read: {remote.stderr.strip() or 'git ls-remote failed'}"
    remote_commit = remote.stdout.split()[0]
    if remote_commit == commit:
        return ""
    known = _git(root, "cat-file", "-e", f"{remote_commit}^{{commit}}").returncode == 0
    if known and _git(root, "merge-base", "--is-ancestor", remote_commit, commit).returncode == 0:
        return None
    return (
        f"origin's main moved: it has commits local main lacks (origin is at "
        f"{remote_commit[:12]}), and they must come into main before it can be pushed"
    )


def check_and_push(commit: str, *, push: bool) -> int:
    """Check *commit* in a private checkout; push it to origin's main when everything passed."""
    root = _worktrees.context.project_root
    subject = _git(root, "log", "-1", "--format=%s", commit).stdout.strip()
    print(f"Checking {commit[:12]} ({subject})", flush=True)
    if push:
        reason = _unpushable(root, commit)
        if reason == "":
            print(f"origin's main is already at {commit[:12]}; nothing to push.")
            return 0
        if reason is not None:
            print(f"Not pushed, nothing checked: {reason}.")
            return 1

    start = time.monotonic()
    _worktrees.sweep_private_checkouts(_worktrees.context.worktrees_dir)
    with (
        _push_log(root, commit) as (log_path, log),
        _worktrees.private_checkout(PUSH_DIR_PREFIX, commit[:12]) as checkout,
    ):
        print(f"Check log: {log_path}", flush=True)
        log.write(f"push check of {commit} ({subject}) in {checkout}\n\n")
        log.flush()
        created = _git(root, "worktree", "add", "--detach", str(checkout), commit)
        if created.returncode != 0:
            print(f"error: the checkout could not be created: {created.stderr.strip()}")
            return 1
        steps = run_checks(checkout, log)

    for step in steps:
        if step.details:
            print(f"\n--- {step.label}: FAIL ---\n{step.details}")
        if step.note:
            print(f"\n--- {step.label}: note ---\n{step.note}")
    print(f"\nComplete output: {log_path}")
    elapsed = f"{time.monotonic() - start:.0f}s"
    failed = [step.label for step in steps if not step.passed]
    if failed:
        retry = "python scripts/push.py" if push else "python scripts/push.py --no-push"
        print(
            f"\nNot pushed ({elapsed}): {', '.join(failed)} failed. Fix every failure, "
            "whatever commit caused it, commit the fixes on main and run "
            f"`{retry}` again ({WORKFLOW})."
        )
        return 1
    if not push:
        print(f"\nEvery check passed ({elapsed}); not pushed (--no-push).")
        return 0

    reason = _push(root, commit)
    if reason is not None:
        print(f"\nNot pushed ({elapsed}): every check passed, but {reason}.")
        return 1
    print(f"\nEvery check passed; pushed {commit[:12]} to origin's main ({elapsed}).")
    main = _git(root, "rev-parse", "-q", "--verify", f"refs/heads/{BRANCH}").stdout.strip()
    if main and main != commit:
        print(f"note: main moved on to {main[:12]} meanwhile; run again to push it.")
    return 0


def _push(root: Path, commit: str) -> str | None:
    """Fast-forward origin's main to *commit*; return why it failed, or None."""
    # A developer's push.followTags setting must not publish extra refs.
    pushed = _git(root, "push", "--no-follow-tags", REMOTE, f"{commit}:refs/heads/{BRANCH}")
    if pushed.returncode == 0:
        return None
    return _unpushable(root, commit) or f"git push failed: {pushed.stderr.strip()}"


def push_hotfix(commit: str) -> int:
    """Push *commit* to origin's main without checking it, for a hotfix release."""
    root = _worktrees.context.project_root
    subject = _git(root, "log", "-1", "--format=%s", commit).stdout.strip()
    reason = _unpushable(root, commit)
    if reason == "":
        print(f"origin's main is already at {commit[:12]}; nothing to push.")
        return 0
    if reason is None:
        reason = _push(root, commit)
    if reason is not None:
        print(f"Not pushed: {reason}.")
        return 1
    print(
        f"Pushed {commit[:12]} ({subject}) to origin's main without checks (--hotfix). "
        "Its main-build CI runs them now; watch it to the end."
    )
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="push.py",
        allow_abbrev=False,
        description=(
            "Check the commit main points to completely in a private checkout and push "
            "it to origin's main only when every check passes."
        ),
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--no-push", action="store_true", help="run the checks only")
    mode.add_argument(
        "--hotfix",
        action="store_true",
        help="push without any check, for a hotfix release; its main-build CI checks it",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    # Tool output may hold characters a legacy Windows code page cannot encode.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    try:
        commit = _git(
            _worktrees.context.project_root,
            "rev-parse",
            "--verify",
            f"refs/heads/{BRANCH}^{{commit}}",
        )
        if commit.returncode != 0:
            print(f"error: cannot resolve the {BRANCH} branch: {commit.stderr.strip()}")
            return 1
        if args.hotfix:
            return push_hotfix(commit.stdout.strip())
        return check_and_push(commit.stdout.strip(), push=not args.no_push)
    except (OSError, subprocess.CalledProcessError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print(
            "\ninterrupted (--no-push)."
            if args.no_push
            else "\ninterrupted. If the push had started, check origin's main before retrying."
        )
        return 130


if __name__ == "__main__":
    sys.exit(main())

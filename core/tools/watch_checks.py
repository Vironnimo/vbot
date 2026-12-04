"""Commands and URL checks vBot runs without a Model: Cron watch checks and context commands.

Cron runs a check before each Run of a watching job and compares its output with
the previous one (``core.automation.cron.WatchChecks``). Chat runs the context
commands of a Project or an Identity Agent when a Session starts
(``run_context_command``, ``chat/context-commands.md``). Every failure raises
``WatchCheckError`` with a message that says what failed, without a final period.

Command. The shell Tool's host shell: PowerShell 7 with the shell Tool's
bootstrap on Windows (UTF-8 console, English messages, plain text), bash
elsewhere (``host_shell_start``), started on pipes and contained in its process
tree by the shell Tool's ``PipeLauncher``. It runs in the job's working directory: the
selected Working Project's directory, or the Agent's Workspace, with
a command's start environment (``unattended_command_environment``). Its output
is stdout and stderr together, as the shell Tool shows them, decoded as UTF-8,
up to ``COMMAND_OUTPUT_MAX_BYTES``; the rest is read and dropped. A non-zero
exit, a shell that cannot run it and a timeout after
``COMMAND_TIMEOUT_SECONDS`` fail the check. Processes the command leaves
running end with the check.

URL. A GET through the shared TLS context that follows redirects, within
``URL_TIMEOUT_SECONDS``; at most ``URL_MAX_BYTES`` of the body are read. Any
address is allowed, local services included: the check runs what the user's
Agent set up, as its shell commands do. An HTML page is reduced to its main
text as web_fetch extracts it; other text is decoded as a browser would. A
status outside 2xx and content that is not text fail the check.

Permission Rules. A job a restricted Session created or changed keeps that
Session's boundary as its ceiling (``CronJob.permission_ceiling``), and every
check applies it: the command is checked as a host-shell line in the job's
working directory (``CommandChecker``) and runs in the confined environment,
which withholds the credentials vBot knows (``credential_names``);
the URL is fetched through the public-HTTP guard (``fetch_public``: public
addresses only, every redirect hop revalidated and checked with ``check_url``)
instead of the open GET above. A refused check fails with the refusal as its
error. ``permission_refusal`` gives the same verdict to the ``cron`` Tool before
it saves a watch. A context command runs under its Session's boundary the same
way when that boundary is restricted.
"""

from __future__ import annotations

import asyncio
import contextlib
import ssl
from collections.abc import Callable, Container, Iterable, Sequence
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

import httpx

from core.agents import default_workspace_dir
from core.automation.cron import CronWatch, WatchCheckError
from core.computers.ssh import SshDirectory, ssh_client_cwd
from core.permissions import (
    CommandChecker,
    PermissionBoundary,
    PermissionCeiling,
    PermissionDenied,
    PermissionRefusal,
)
from core.sessions import AGENT_DEFAULT_PROJECT, SessionAddress, WorkingProjectChoice
from core.tools._command_launch import PipeLauncher, ShellProcess
from core.tools._powershell import PowerShellRequest
from core.tools._public_http import PublicFetchError, _decoded, fetch_public
from core.tools.process_tree import ProcessTreeTracker, track_process_tree
from core.tools.shell import (
    HOST_SHELL_KIND,
    HostShellMissingError,
    HostShellStart,
    host_shell_start,
)
from core.tools.shell_environment import (
    NO_CLI_LAUNCHERS,
    CliLaunchers,
    unattended_command_environment,
)
from core.tools.web_fetch import is_html_page, is_textual_content_type, looks_binary
from core.utils.http_status import is_retryable_status, parse_retry_after
from core.utils.logging import get_logger
from core.utils.tls import shared_ssl_context
from core.utils.workers import BoundedWorkerPool, settle_before_cancelling

if TYPE_CHECKING:
    from core.projects import AgentResolver
    from core.sessions import ChatSessionManager

COMMAND_TIMEOUT_SECONDS = 60
COMMAND_OUTPUT_MAX_BYTES = 64 * 1024
URL_TIMEOUT_SECONDS = 30
URL_MAX_BYTES = 1024 * 1024

# How long output may still arrive after the shell exited before the check ends
# what the command left running.
_DRAIN_SECONDS = 1.0
# The end of a failed command's output its error shows.
_ERROR_TAIL_CHARS = 300
_HEADERS = {
    "User-Agent": "vBot-Watch",
    "Accept": "text/html, application/json, text/plain;q=0.9, */*;q=0.8",
}
# Shell starts, process kills, Project reads and page extraction.
_WORKERS = BoundedWorkerPool(name="watch-checks", max_workers=2)

_LOGGER = get_logger("tools.watch_checks")

# The boundary of a job's ceiling for a check of the job's Agent and Project
# (no Agent: a URL check); blocking.
CeilingBoundary = Callable[
    [PermissionCeiling, str | None, str | None, str | None], PermissionBoundary
]


class _Projects(Protocol):
    def get(self, project_id: str) -> Any: ...


class WatchCheckRunner:
    """Run Cron watch checks and context commands for this vBot instance."""

    def __init__(
        self,
        *,
        agent_resolver: AgentResolver,
        sessions: ChatSessionManager,
        projects: _Projects,
        data_root: Path,
        launcher: PipeLauncher,
        tracker: ProcessTreeTracker = track_process_tree,
        transport: httpx.AsyncBaseTransport | None = None,
        command_checker: CommandChecker | None = None,
        ceiling_boundary: CeilingBoundary | None = None,
        credential_names: Callable[[], Container[str]] = frozenset,
        cli_launchers: CliLaunchers = NO_CLI_LAUNCHERS,
        protected_folders: Callable[[], Iterable[str]] = tuple,
    ) -> None:
        self._cli_launchers = cli_launchers
        self._protected_folders = protected_folders
        self._agent_resolver = agent_resolver
        self._sessions = sessions
        self._credential_names = credential_names
        self._projects = projects
        self._data_root = data_root
        self._launcher = launcher
        self._tracker = tracker
        self._transport = transport
        self._checker = command_checker
        self._ceiling_boundary = ceiling_boundary

    async def permission_refusal(
        self,
        watch: CronWatch,
        *,
        agent_id: str,
        project_id: str | None,
        session_id: str | None = None,
        working_project_id: WorkingProjectChoice = AGENT_DEFAULT_PROJECT,
        ceiling: PermissionCeiling | None,
    ) -> PermissionRefusal | None:
        """The refusal of *watch* under a job's *ceiling*, or None (also without one).

        A command whose working directory is not available yet is left to its
        first check, which reports that.
        """
        if ceiling is None:
            return None
        try:
            if watch.kind == "url":
                return (await self._boundary(ceiling, None, None, None)).check_url(watch.target)
            workdir, working_project = await self._workdir(
                agent_id, project_id, session_id, working_project_id
            )
            boundary = await self._boundary(ceiling, agent_id, project_id, working_project)
        except WatchCheckError:
            return None
        return await self._command_refusal(
            watch.target, workdir, boundary, self._credential_names()
        )

    async def run_command(
        self,
        command: str,
        *,
        agent_id: str,
        project_id: str | None,
        session_id: str | None = None,
        working_project_id: WorkingProjectChoice = AGENT_DEFAULT_PROJECT,
        ceiling: PermissionCeiling | None = None,
    ) -> str:
        """Run ``command`` in the job's working directory; its output."""
        workdir, working_project = await self._workdir(
            agent_id, project_id, session_id, working_project_id
        )
        withheld: Container[str] | None = None
        if ceiling is not None:
            withheld = self._credential_names()
            boundary = await self._boundary(ceiling, agent_id, project_id, working_project)
            refused = await self._command_refusal(command, workdir, boundary, withheld)
            if refused is not None:
                raise WatchCheckError(_refused(refused))
        code, text = await self._run(command, workdir, withheld, noun="check command")
        if code != 0:
            raise WatchCheckError(_exit_problem(code, text, "check command"))
        return text

    async def run_context_command(
        self, command: str, *, workdir: Path | SshDirectory, boundary: PermissionBoundary
    ) -> tuple[int, str]:
        """Run a Session's context ``command`` in ``workdir``; its exit code and output.

        A non-zero exit still returns what the command printed. A restricted
        ``boundary`` checks the command first and runs it confined, as the shell
        Tool runs it for that Session.
        """
        withheld: Container[str] | None = None
        if isinstance(workdir, SshDirectory):
            try:
                boundary.require_ssh_access()
            except PermissionDenied as error:
                raise WatchCheckError(str(error)) from error
            return await self._run(command, workdir, None, noun="command")
        if boundary.restricted:
            withheld = self._credential_names()
            refused = await self._command_refusal(command, workdir, boundary, withheld)
            if refused is not None:
                raise WatchCheckError(
                    refused.message(outcome="The command was not run").rstrip(".")
                )
        if not await _WORKERS.run(workdir.is_dir):
            raise WatchCheckError(
                f"The command did not run: its working directory {workdir} does not exist"
            )
        return await self._run(command, workdir, withheld, noun="command")

    async def _run(
        self,
        command: str,
        workdir: Path | SshDirectory,
        withheld: Container[str] | None,
        *,
        noun: str,
    ) -> tuple[int, str]:
        """Run ``command`` in the host shell; its exit code and output.

        ``noun`` names the command in failures: a shell that cannot run it, a
        PowerShell that did not run it, and a timeout.
        """
        try:
            if isinstance(workdir, SshDirectory):
                from core.tools.shell import ssh_shell_start

                start = await _WORKERS.run(ssh_shell_start, workdir, command)
                client_cwd = ssh_client_cwd()
            else:
                start = await _WORKERS.run(
                    _shell_start,
                    command,
                    workdir,
                    withheld,
                    self._protected_folders,
                    self._cli_launchers,
                )
                client_cwd = workdir
        except UnicodeEncodeError:
            raise WatchCheckError(
                f"The {noun} did not run: the shell request contains an unpaired Unicode surrogate."
            ) from None
        except (HostShellMissingError, OSError, ValueError) as error:
            raise WatchCheckError(f"The {noun} did not run: {error}") from error
        try:
            process = await self._launcher.launch(
                start.argv,
                client_cwd,
                start.env,
                self._tracker,
                start.request,
                warm=start.warm and withheld is None,
            )
        except OSError as error:
            raise WatchCheckError(f"The {noun} could not start: {error}") from error
        output = _CappedOutput(COMMAND_OUTPUT_MAX_BYTES)
        reader = asyncio.create_task(_read_into(process, output))
        try:
            try:
                async with asyncio.timeout(COMMAND_TIMEOUT_SECONDS):
                    code = await process.wait()
            except TimeoutError:
                raise WatchCheckError(
                    f"The {noun} timed out after {COMMAND_TIMEOUT_SECONDS} seconds"
                ) from None
            await asyncio.wait({reader}, timeout=_DRAIN_SECONDS)
        finally:
            # Ends what the command left running, and with it the output.
            await settle_before_cancelling(_WORKERS.run(_release, process))
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
        if isinstance(workdir, SshDirectory) and code == 255:
            raise WatchCheckError(
                f"The SSH connection to {workdir.host} ended; the command outcome is unknown",
                transient=False,
            )
        displayed_cwd = workdir.display_path if isinstance(workdir, SshDirectory) else str(workdir)
        if (
            process.request_received is not True
            and (problem := _not_run_problem(code, start, displayed_cwd, noun)) is not None
        ):
            raise WatchCheckError(problem)
        return code, output.text()

    async def fetch_url(self, url: str, *, ceiling: PermissionCeiling | None = None) -> str:
        """GET ``url``; its main text for an HTML page, else the decoded body."""
        if ceiling is not None:
            return await self._fetch_guarded(url, await self._boundary(ceiling, None, None, None))
        try:
            async with (
                asyncio.timeout(URL_TIMEOUT_SECONDS),
                httpx.AsyncClient(
                    verify=shared_ssl_context(),
                    follow_redirects=True,
                    timeout=URL_TIMEOUT_SECONDS,
                    headers=_HEADERS,
                    transport=self._transport,
                ) as client,
                client.stream("GET", url) as response,
            ):
                if not 200 <= response.status_code < 300:
                    raise WatchCheckError(
                        f"The watched URL answered HTTP {response.status_code}",
                        transient=is_retryable_status(response.status_code, idempotent=True),
                        retry_after=parse_retry_after(response.headers),
                    )
                content_type = response.headers.get("content-type", "")
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk[: URL_MAX_BYTES - len(body)])
                    if len(body) >= URL_MAX_BYTES:
                        break
                final_url = str(response.url)
        except TimeoutError, httpx.TimeoutException:
            raise WatchCheckError(
                f"The watched URL did not answer within {URL_TIMEOUT_SECONDS} seconds",
                transient=True,
            ) from None
        except httpx.HTTPError as error:
            raise WatchCheckError(
                f"The watched URL could not be fetched: {str(error) or type(error).__name__}",
                transient=isinstance(error, (httpx.NetworkError, httpx.RemoteProtocolError))
                and not _certificate_failure(error),
            ) from error
        return await _WORKERS.run(_page_text, bytes(body), content_type, final_url)

    async def _fetch_guarded(self, url: str, boundary: PermissionBoundary) -> str:
        """GET ``url`` for a job with a ceiling: public addresses its rules allow."""
        try:
            async with asyncio.timeout(URL_TIMEOUT_SECONDS):
                response = await fetch_public(
                    url,
                    accept=_HEADERS["Accept"],
                    max_bytes=URL_MAX_BYTES,
                    permissions=boundary,
                    truncate=True,
                )
        except TimeoutError:
            raise WatchCheckError(
                f"The watched URL did not answer within {URL_TIMEOUT_SECONDS} seconds",
                transient=True,
            ) from None
        except PermissionDenied as error:
            raise WatchCheckError(_refused(error.refusal)) from error
        except PublicFetchError as error:
            raise WatchCheckError(
                f"The watched URL could not be fetched: {str(error).rstrip('.')}",
                transient=error.retryable,
                retry_after=error.retry_after,
            ) from error
        content_type = response.headers.get("content-type", "")
        return await _WORKERS.run(_page_text, response.content, content_type, response.url)

    async def _boundary(
        self,
        ceiling: PermissionCeiling,
        agent_id: str | None,
        project_id: str | None,
        working_project_id: str | None,
    ) -> PermissionBoundary:
        if self._ceiling_boundary is None:
            raise WatchCheckError(
                "The check did not run: this vBot cannot apply the job's permission rules"
            )
        try:
            return await _WORKERS.run(
                self._ceiling_boundary, ceiling, agent_id, project_id, working_project_id
            )
        except Exception as error:
            owner = f"Project {project_id}" if project_id is not None else f"Agent {agent_id}"
            raise WatchCheckError(
                f"The check did not run: {owner} is not available: {error}"
            ) from error

    async def _command_refusal(
        self,
        command: str,
        workdir: Path,
        boundary: PermissionBoundary,
        credential_names: Container[str],
    ) -> PermissionRefusal | None:
        if self._checker is None:
            return boundary.refusal(
                "command",
                command,
                "unanalyzable",
                detail="this vBot cannot analyze commands to check them",
            )
        environment = await _WORKERS.run(
            partial(
                unattended_command_environment,
                cli_launchers=self._cli_launchers,
                confined=True,
                credential_names=credential_names,
            )
        )
        return await self._checker.check_line(
            boundary,
            command,
            shell=HOST_SHELL_KIND,
            cwd=workdir,
            env=environment.complete(),
            home=Path.home(),
        )

    async def _workdir(
        self,
        agent_id: str,
        project_id: str | None,
        session_id: str | None,
        requested: WorkingProjectChoice,
    ) -> tuple[Path, str | None]:
        """The same Working Project or Workspace the job's Run uses."""
        try:
            if session_id is not None:
                await self._sessions.get_async(SessionAddress(project_id, agent_id, session_id))
            agent = await self._agent_resolver.resolve_agent_async(
                project_id, agent_id, session_id=session_id, require_model=False
            )
            working_project = await self._agent_resolver.resolve_working_project_async(
                project_id,
                agent,
                session_id=session_id,
                requested=AGENT_DEFAULT_PROJECT if project_id is not None else requested,
            )
            if working_project is not None:
                project = await _WORKERS.run(self._projects.get, working_project)
                if project.ssh_directory is not None:
                    raise WatchCheckError("Command checks require a server working directory.")
                path = Path(project.cwd)
            else:
                if (
                    session_id is not None
                    and (
                        await self._sessions.working_project_async(
                            SessionAddress(project_id, agent_id, session_id)
                        )
                    ).ssh_directory
                    is not None
                ):
                    raise WatchCheckError("Command checks require a server working directory.")
                workspace = getattr(agent, "workspace", None)
                path = (
                    Path(workspace)
                    if workspace is not None
                    else default_workspace_dir(self._data_root, agent_id)
                )
        except Exception as error:
            owner = f"Project {project_id}" if project_id is not None else f"Agent {agent_id}"
            raise WatchCheckError(
                f"The check command did not run: {owner} is not available: {error}"
            ) from error
        if not await _WORKERS.run(path.is_dir):
            raise WatchCheckError(
                f"The check command did not run: its working directory {path} does not exist"
            )
        return path, working_project


def _shell_start(
    command: str,
    workdir: Path,
    withheld: Container[str] | None,
    protected_folders: Callable[[], Iterable[str]],
    cli_launchers: CliLaunchers,
) -> HostShellStart:
    """The host shell for a check, confined when *withheld* (the credentials vBot
    knows) is given; blocking: the environment reads the registry on Windows."""
    environment = unattended_command_environment(
        cli_launchers=cli_launchers,
        confined=withheld is not None,
        credential_names=withheld or frozenset(),
    )
    return host_shell_start(command, workdir, environment, protected_folders())


def _refused(refusal: PermissionRefusal) -> str:
    """A refused check's error, for the user's alert as for the Agent reading the job."""
    return f"The check did not run: {refusal.watch_message()}".rstrip(".")


class _CappedOutput:
    """The first bytes of a command's output; later bytes are counted and dropped."""

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._data = bytearray()

    def add(self, chunk: bytes) -> None:
        room = self._limit - len(self._data)
        if room > 0:
            self._data.extend(chunk[:room])

    def text(self) -> str:
        return self._data.decode("utf-8", errors="replace")


async def _read_into(process: ShellProcess, output: _CappedOutput) -> None:
    while chunk := await process.read():
        output.add(chunk)


def _release(process: ShellProcess) -> None:
    """End the command's process tree and release its pipes and tracking; blocking."""
    try:
        process.kill()
    except OSError as error:
        _LOGGER.warning("Watch check processes may still run (pid=%s): %s", process.pid, error)
    with contextlib.suppress(Exception):
        process.tree.close()
    with contextlib.suppress(Exception):
        process.close()


def _not_run_problem(code: int, start: HostShellStart, workdir: str, noun: str) -> str | None:
    """Why PowerShell did not run the command behind exit ``code``, or ``None``."""
    reason = (
        start.request.not_run_codes.get(code)
        if isinstance(start.request, PowerShellRequest)
        else None
    )
    if reason == "workdir_unavailable":
        return f"The {noun} did not run: PowerShell could not enter {workdir}"
    if reason == "language_mode_unavailable":
        return f"The {noun} did not run: PowerShell runs in a restricted language mode"
    if reason == "guards_unavailable":
        return f"The {noun} did not run: vBot could not load its PowerShell command guards"
    if reason is not None:
        return f"The {noun} did not run: PowerShell could not read it"
    return None


def _exit_problem(code: int, output: str, noun: str) -> str:
    tail = _last_line(output)
    return f"The {noun} exited with code {code}" + (f": {tail}" if tail else "")


def _last_line(output: str) -> str:
    lines: Sequence[str] = [line.strip() for line in output.splitlines() if line.strip()]
    if not lines:
        return ""
    last = lines[-1]
    return last if len(last) <= _ERROR_TAIL_CHARS else f"{last[: _ERROR_TAIL_CHARS - 1]}…"


def _whole_characters(content: bytes) -> bytes:
    """A cut body without the UTF-8 character the cut split.

    That one character would fail the whole body as UTF-8, so it would decode as
    Windows-1252. A body that is not UTF-8 before its end stays as it is.
    """
    try:
        content.decode("utf-8")
    except UnicodeDecodeError as error:
        if error.reason == "unexpected end of data":
            return content[: error.start]
    return content


def _certificate_failure(error: BaseException) -> bool:
    while True:
        if isinstance(error, ssl.SSLCertVerificationError):
            return True
        cause = error.__cause__ or error.__context__
        if cause is None or cause is error:
            return False
        error = cause


def _page_text(content: bytes, content_type: str, url: str) -> str:
    """A fetched body as text: an HTML page's main text, other text decoded; blocking."""
    media_type = content_type.split(";", 1)[0].strip().lower()
    if not is_textual_content_type(media_type) and (
        media_type not in {"", "application/octet-stream"} or looks_binary(content)
    ):
        raise WatchCheckError(
            f"The watched URL answered with {media_type or 'binary data'}, not text"
        )
    if len(content) >= URL_MAX_BYTES:
        content = _whole_characters(content)
    text = _decoded(content, content_type)
    if not is_html_page(media_type, text):
        return text
    # HTML codecs load only for pages.
    from core.tools._web_fetch_html import extract_views

    main, _page, _metadata, _warnings = extract_views(text, url, include_links=False)
    return main

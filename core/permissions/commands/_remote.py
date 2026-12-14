"""Network targets, local connection commands and file transfers for SSH clients and rsync."""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Sequence
from dataclasses import replace
from typing import TYPE_CHECKING

from core.permissions.commands import _paths
from core.permissions.commands._nesting import nested, nested_program
from core.permissions.commands._specs import AccessKind
from core.permissions.commands._state import Context, joined_path, sibling
from core.permissions.commands._syntax import RawCommand, Word

if TYPE_CHECKING:
    from core.permissions.commands._analysis import Analysis

# [user@]host:path, as git, scp and rsync name a remote.
_SCP_TARGET = re.compile(r"^(?:[^@/\\\s:]+@)?(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9][\w.-]*):(?!//)")
_NETWORK_URL = re.compile(
    r"^(?!file://)[A-Za-z][A-Za-z0-9+.-]*://(?:[^@/]+@)?"
    r"(\[[0-9A-Fa-f:.]+\]|[^:/?#]+)",
    re.IGNORECASE,
)


def is_local(text: str) -> bool:
    if "://" in text:
        return False
    return _SCP_TARGET.match(text) is None or (
        _paths.WINDOWS and re.match(r"^[A-Za-z]:", text) is not None
    )


# Programs that reach other hosts ----------------------------------------------

_SSH_VALUES = frozenset(
    {
        "-b", "-c", "-D", "-E", "-e", "-F", "-I", "-i", "-J", "-L", "-l", "-m", "-O", "-o",
        "-p", "-P", "-Q", "-R", "-S", "-W", "-w", "-B",
    }
)  # fmt: skip
_SSH_READS = frozenset({"-F", "-i"})
_SSH_SETTING = re.compile(r"^\s*([a-zA-Z]+)(?:\s*=\s*|\s+)(.+)$", re.S)


def _ssh_host(analysis: Analysis, text: str | None, source: str) -> None:
    if text is None:
        analysis.unresolve("url", source, "the address is computed when it runs")
        return
    # A bare IPv6 literal is not an scp-style host:path pair.
    host = text.rsplit("@", 1)[-1]
    if host.count(":") >= 2 and not host.startswith("["):
        try:
            address = ipaddress.IPv6Address(host)
        except ValueError:
            pass
        else:
            analysis.add_host(str(address), source)
            return
    if not add_network_target(analysis, text, source, bare=True):
        analysis.unresolve("url", source, "the address cannot be resolved before it runs")


def _ssh_option(
    analysis: Analysis, context: Context, raw: RawCommand, name: str, option: str, value: Word
) -> None:
    """Local effects of OpenSSH's explicit -o settings and connection options."""
    text = analysis.literal_of(context, raw, value)
    if option == "-o":
        if text is None:
            analysis.unresolve(
                "command", value.source, f"{name} runs a command computed when it runs"
            )
            return
        setting = _SSH_SETTING.fullmatch(text)
        if setting is None:
            return
        key, text = setting[1].lower(), setting[2].strip()
        if key in ("proxycommand", "localcommand"):
            if text.lower() == "none":
                return
            if "%" in text:
                # The client expands tokens such as %h before starting the shell.
                analysis.unresolve(
                    "command", value.source, f"{name} runs a command computed when it runs"
                )
                return
            nested(
                analysis,
                context,
                raw,
                "cmd" if _paths.WINDOWS and context.shell != "bash" else "bash",
                text,
            )
            return
        option = {"proxyjump": "-J", "controlpath": "-S", "identityfile": "-i"}.get(key, "")
        text = text.strip('"')
        value = value.part(text)
        name = "ssh"  # These settings belong to ssh even when passed by scp.
    # OpenSSH expands these paths itself, even in quoted values or rsync's argv.
    if option == "-i" or (name == "ssh" and option == "-S"):
        value = replace(value, tilde=True)
    if option in _SSH_READS:
        analysis.access(context, raw, "read", value, glob=False, tier="a")
    elif option == "-J":
        if text is not None and text.lower() == "none":
            return
        for hop in text.split(",") if text is not None else (None,):
            _ssh_host(analysis, hop, value.source)
    elif name in ("scp", "sftp") and option in ("-S", "-D"):
        # A single executable name, not shell text or ssh's control socket.
        nested_program(analysis, context, raw, [value])
    elif name == "ssh" and option in ("-E", "-S"):
        if option == "-S":
            if (text or "").lower() == "none":
                return
            if "%" in (text or ""):
                analysis.unresolve("path_write", value.source, "the path is computed when it runs")
                return
        analysis.access(context, raw, "write", value, glob=False, tier="a")


def handle_remote_shell(
    analysis: Analysis,
    context: Context,
    raw: RawCommand,
    name: str,
    arguments: Sequence[Word],
    fed: bool,
) -> None:
    """The host is the first operand; options can start a local connection command."""
    location = analysis.first(context, raw)
    index = 0
    consumed: set[int] = set()
    host_seen = False
    while index < len(arguments):
        word = arguments[index]
        text = analysis.value(context, word, location).text
        index += 1
        if text is None:
            if name in ("ssh", "sftp") and (not host_seen or word.source.startswith("-")):
                analysis.unresolve(
                    "command", word.source, f"{name} runs a command computed when it runs"
                )
            continue
        if text == "--":
            if not host_seen and index < len(arguments):
                host = arguments[index]
                _ssh_host(analysis, analysis.literal_of(context, raw, host), host.source)
                consumed.add(id(host))
            break
        if text.startswith("-") and len(text) >= 2:
            for position, letter in enumerate(text[1:], 2):
                option = "-" + letter
                if option not in _SSH_VALUES:
                    continue
                if position < len(text):
                    value = word.part(text[position:])
                elif index < len(arguments):
                    value = arguments[index]
                    index += 1
                else:
                    break
                consumed.update((id(value), id(word)))
                _ssh_option(analysis, context, raw, name, option, value)
                break
            continue
        if host_seen:
            break
        _ssh_host(analysis, text, word.source)
        consumed.add(id(word))
        if name != "ssh":
            break
        host_seen = True  # ssh also accepts options immediately after the host.
    analysis.tier_b(context, raw, [word for word in arguments if id(word) not in consumed])


def _rsync_command(text: str) -> list[Word]:
    """rsync -e splits on spaces, with doubled quotes and literal backslashes."""
    words: list[Word] = []
    quote = ""
    token: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        index += 1
        if quote:
            if char == quote:
                if index == len(text) or text[index] != quote:
                    quote = ""
                    continue
                index += 1
        elif char in "'\"":
            quote = char
            token.append("")  # Keep empty quoted arguments in their original positions.
            continue
        elif char == " ":
            if token:
                words.append(Word.literal("".join(token)))
                token.clear()
            continue
        token.append(char)
    if quote:
        return []
    if token:
        words.append(Word.literal("".join(token)))
    return words


def transfer_options(
    analysis: Analysis,
    context: Context,
    raw: RawCommand,
    name: str,
    values: Sequence[tuple[str, Word, AccessKind | None]],
    paths: Sequence[Word],
) -> set[int]:
    """Record local helpers and receiver paths, returning the remote operand positions."""
    remote: set[int] = set()
    for index, path in enumerate(paths):
        text = analysis.literal_of(context, raw, path)
        if text is not None and not is_local(text):
            add_network_target(analysis, text, path.source)
            remote.add(index)
    for option, value, _ in values:
        if name == "scp":
            _ssh_option(analysis, context, raw, name, option, value)
            continue
        text = analysis.literal_of(context, raw, value)
        if option in ("-e", "--rsh"):
            words = _rsync_command(text or "")
            if words:
                nested_program(analysis, context, raw, words)
            else:
                analysis.unresolve(
                    "command", value.source, "rsync runs a command computed when it runs"
                )
        elif option in ("--write-batch", "--only-write-batch") and text is not None:
            analysis.access(context, raw, "write", value.part(text + ".sh"), glob=False, tier="a")
        elif (
            option in ("--backup-dir", "-T", "--temp-dir", "--partial-dir")
            and len(paths) - 1 not in remote
        ):
            targets = [value]
            if (
                text
                and paths
                and not text.startswith(("/", "\\"))
                and not re.match(r"^[A-Za-z]:", text)
            ):
                destination = paths[-1]
                targets = [joined_path(destination, value)]
                # With a single source, a destination without a trailing slash
                # may name a file. Then rsync works in the enclosing folder.
                if len(paths) == 2 and not (
                    analysis.literal_of(context, raw, destination) or ""
                ).endswith(("/", "\\")):
                    targets.append(sibling(destination, text))
            for target in targets:
                analysis.access(context, raw, "write", target, glob=False, tier="a", subtree=True)
    return remote


def add_network_target(analysis: Analysis, text: str, source: str, *, bare: bool = False) -> bool:
    """Record the host *text* reaches (``user@host:path``, ``ssh://host``; with *bare* a
    plain ``[user@]host[:port]``); False when it names no remote host."""
    if text.lower().startswith(("http://", "https://")):
        analysis.add_url(text, source)
        return True
    match = _NETWORK_URL.match(text) or _SCP_TARGET.match(text)
    if match is not None and not re.match(r"^[A-Za-z]:[\\/]", text):
        analysis.add_host(match.group(1), source)
        return True
    if bare:
        host = text.rsplit("@", 1)[-1]
        host = re.sub(r":\d+$", "", host)
        if re.fullmatch(r"(?:\[[0-9A-Fa-f:.]+\]|[^\W_][\w.-]*)", host):
            analysis.add_host(host, source)
            return True
    return False

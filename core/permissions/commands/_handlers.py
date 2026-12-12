"""Programs whose arguments need more than a ``ProgramSpec``: find, tar, dd, unzip,
curl and wget, icacls and attrib, git, python, and programs that reach other hosts.

Each handler gets the program's arguments after its name (and, for programs
with ``GLOBAL_OPTIONS``, after those) and records accesses, URLs and hosts on
the ``Analysis``. ``program_outputs`` is the fallback for programs without a
spec: their ``OUTPUT_OPTIONS`` are writes, every other word tier B.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from core.permissions.commands import _git_files, _git_metadata, _paths
from core.permissions.commands._docker import handle_docker
from core.permissions.commands._specs import (
    ATTACHED_OUTPUT_OPTIONS,
    OUTPUT_OPTIONS,
    POSIX_SHELLS,
    PROGRAMS,
    PYTHON_SHORT_VALUE_OPTION,
    VENV_MODULES,
    AccessKind,
)
from core.permissions.commands._state import Context, relative_to
from core.permissions.commands._syntax import RawCommand, Word

if TYPE_CHECKING:
    from core.permissions.commands._analysis import Analysis

# (analysis, context, raw, program name, arguments, fed by xargs)
type Handler = Callable[[Analysis, Context, RawCommand, str, Sequence[Word], bool], None]


def _handle_certutil(
    analysis: Analysis,
    context: Context,
    raw: RawCommand,
    name: str,
    arguments: Sequence[Word],
    fed: bool,
) -> None:
    """The conversion verbs take an input, an output, then an optional numeric format."""
    operands: list[Word] = []
    conversion = ""
    words = iter(arguments)
    for word in words:
        text = (analysis.literal_of(context, raw, word) or "").lower()
        switch = text[1:] if text.startswith(("-", "/")) else ""
        if switch in ("pin", "sid"):
            next(words, None)
        elif switch in ("decode", "encode", "decodehex", "encodehex"):
            conversion = switch
        elif not conversion or switch in (
            "f",
            "unicode",
            "gmt",
            "seconds",
            "v",
            "privatekey",
            "nocr",
            "nocrlf",
            "unicodetext",
        ):
            continue
        elif text.startswith("-"):
            analysis.unresolve(
                "path_write", word.source, "the certutil options do not identify one output file"
            )
        else:
            operands.append(word)
    if not conversion:
        analysis.apply_spec(context, raw, name, PROGRAMS[name], arguments, fed=fed)
        return
    if len(operands) > 2 and not (len(operands) == 3 and conversion.endswith("hex")):
        analysis.unresolve(
            "path_write", raw.source, "the certutil options do not identify one output file"
        )
        return
    for index, word in enumerate(operands[:2]):
        analysis.access(context, raw, "write" if index else "read", word, glob=False, tier="a")


def _handle_find(
    analysis: Analysis,
    context: Context,
    raw: RawCommand,
    name: str,
    arguments: Sequence[Word],
    fed: bool,
) -> None:
    location = analysis.first(context, raw)
    texts = [analysis.value(context, word, location).text for word in arguments]
    roots: list[Word] = []
    index = 0
    while (
        index < len(arguments) and texts[index] is not None and texts[index] in ("-H", "-L", "-P")
    ):
        index += 1
    while index < len(arguments):
        text = texts[index]
        if text is not None and (text.startswith("-") or text in ("(", "!", ")")):
            break
        roots.append(arguments[index])
        index += 1
    roots = roots or [Word.literal(".", source=raw.source)]
    writes = False
    expression = list(zip(arguments[index:], texts[index:], strict=True))
    position = 0
    while position < len(expression):
        word, text = expression[position]
        position += 1
        if text == "-delete":
            writes = True
        elif text in ("-fprint", "-fprint0", "-fprintf", "-fls"):
            if position < len(expression):
                analysis.access(
                    context, raw, "write", expression[position][0], glob=False, tier="a"
                )
        elif text in ("-exec", "-execdir", "-ok", "-okdir"):
            inner: list[Word] = []
            while position < len(expression) and expression[position][1] not in (";", "+"):
                inner.append(expression[position][0])
                position += 1
            position += 1
            if inner:
                inner_name = analysis.value(context, inner[0], location).text
                if inner_name is None:
                    analysis.unresolve(
                        "command", raw.source, "find -exec runs a command computed when it runs"
                    )
                    continue
                program = _paths.program_name(inner_name).lower()
                spec = PROGRAMS.get(program)
                analysis.emit(
                    context,
                    _paths.program_name(inner_name),
                    [w for w in inner[1:] if analysis.value(context, w, location).text != "{}"],
                    raw,
                )
                if spec is None or "write" in (spec.operands, spec.last) or program in POSIX_SHELLS:
                    writes = True
                others = [w for w in inner[1:] if analysis.value(context, w, location).text != "{}"]
                analysis.tier_b(context, raw, others)
        del word
    found = []
    for root in roots:
        found += analysis.access(context, raw, "read", root, glob=True, tier="a", subtree=True)
        if writes:
            analysis.access(context, raw, "write", root, glob=True, tier="a", subtree=True)
    if raw.pipeline is not None:
        listing = analysis.resolve_listing(context, raw, roots, recursive=True)
        context.listings[(raw.pipeline.id, raw.pipeline.index)] = listing
    del found


def _handle_tar(
    analysis: Analysis,
    context: Context,
    raw: RawCommand,
    name: str,
    arguments: Sequence[Word],
    fed: bool,
) -> None:
    location = analysis.first(context, raw)
    archive: Word | None = None
    directory: Word | None = None
    mode = "list"
    operands: list[Word] = []
    index = 0
    while index < len(arguments):
        word = arguments[index]
        text = analysis.value(context, word, location).text
        index += 1
        if text is None:
            operands.append(word)
            continue
        letters = ""
        if text.startswith("--"):
            option, _, attached = text.partition("=")
            if option in ("--file", "--directory"):
                value = (
                    word.part(attached)
                    if attached
                    else (arguments[index] if index < len(arguments) else None)
                )
                if not attached:
                    index += 1
                if option == "--file":
                    archive = value
                else:
                    directory = value
            elif option in ("--extract", "--get"):
                mode = "extract"
            elif option in ("--create", "--append", "--update", "--concatenate"):
                mode = "create"
            continue
        if text.startswith("-") or (index == 1 and re.match(r"^[A-Za-z]+$", text)):
            letters = text.lstrip("-")
            for position, letter in enumerate(letters):
                if letter == "x":
                    mode = "extract"
                elif letter in "cru":
                    mode = "create"
                elif letter in "fC":
                    rest = letters[position + 1 :]
                    value = (
                        word.part(rest)
                        if rest
                        else (arguments[index] if index < len(arguments) else None)
                    )
                    if not rest:
                        index += 1
                    if letter == "f":
                        archive = value
                    else:
                        directory = value
                    break
            continue
        operands.append(word)
    target = directory or Word.literal(".", source=raw.source)
    if mode == "extract":
        if archive is not None:
            analysis.access(context, raw, "read", archive, glob=False, tier="a")
        analysis.access(context, raw, "write", target, glob=False, tier="a", subtree=True)
    elif mode == "create":
        if archive is not None:
            analysis.access(context, raw, "write", archive, glob=False, tier="a")
        for operand in operands:
            analysis.access(
                context,
                raw,
                "read",
                relative_to(operand, directory),
                glob=True,
                tier="a",
                subtree=True,
            )
    elif archive is not None:
        analysis.access(context, raw, "read", archive, glob=False, tier="a")


def _handle_dd(
    analysis: Analysis,
    context: Context,
    raw: RawCommand,
    name: str,
    arguments: Sequence[Word],
    fed: bool,
) -> None:
    location = analysis.first(context, raw)
    for word in arguments:
        text = analysis.value(context, word, location).text
        if text is None:
            if word.source.startswith(("of=", "if=")):
                analysis.unresolve(
                    "path_write" if word.source.startswith("of=") else "path_read",
                    word.source,
                    "the path is computed when it runs",
                )
            continue
        key, equals, value = text.partition("=")
        if equals and key in ("if", "of"):
            analysis.access(
                context,
                raw,
                "read" if key == "if" else "write",
                word.part(value),
                glob=False,
                tier="a",
            )


def _handle_unzip(
    analysis: Analysis,
    context: Context,
    raw: RawCommand,
    name: str,
    arguments: Sequence[Word],
    fed: bool,
) -> None:
    location = analysis.first(context, raw)
    texts = [analysis.value(context, word, location).text for word in arguments]
    destination: Word | None = None
    listing_only = False
    archive: Word | None = None
    index = 0
    while index < len(arguments):
        text = texts[index]
        if text == "-d" and index + 1 < len(arguments):
            destination = arguments[index + 1]
            index += 2
            continue
        if text is not None and text.startswith("-"):
            listing_only = (
                listing_only
                or any(letter in text for letter in "lvtZ")
                and not text.startswith("--")
            )
            if text == "-x":
                break
        elif archive is None:
            archive = arguments[index]
        index += 1
    if archive is not None:
        analysis.access(context, raw, "read", archive, glob=True, tier="a")
    if not listing_only:
        analysis.access(
            context,
            raw,
            "write",
            destination or Word.literal(".", source=raw.source),
            glob=False,
            tier="a",
            subtree=True,
        )


def _handle_download(
    analysis: Analysis,
    context: Context,
    raw: RawCommand,
    name: str,
    arguments: Sequence[Word],
    fed: bool,
) -> None:
    """curl and wget: where downloads land and which files they upload."""
    location = analysis.first(context, raw)
    program = name.lower()
    writes = _CURL_WRITES if program == "curl" else _WGET_WRITES
    reads = _CURL_READS if program == "curl" else _WGET_READS
    options = _CURL_VALUES if program == "curl" else _WGET_VALUES
    remote_name = program == "wget"
    operands: list[Word] = []
    connections: list[tuple[str, str | None, str]] = []
    ended = False
    index = 0
    while index < len(arguments):
        word = arguments[index]
        text = analysis.value(context, word, location).text
        index += 1
        if text == "--":
            ended = True
            continue
        if ended or text is None or not text.startswith("-"):
            operands.append(word)
            continue
        option, equals, attached = text.partition("=") if text.startswith("--") else (text, "", "")
        if not option.startswith("--") and len(option) > 2:
            for position, letter in enumerate(option[1:], start=1):
                short = "-" + letter
                if program == "curl" and short in ("-O", "-J"):
                    remote_name = True
                if short in writes or short in reads or short in options:
                    attached = option[position + 1 :]
                    option, equals = short, "=" if attached else ""
                    break
            else:
                continue
        if program == "curl" and option in ("-O", "--remote-name", "--remote-name-all", "-J"):
            remote_name = True
            continue
        if program == "wget" and option in ("-O", "--output-document", "-P", "--directory-prefix"):
            remote_name = False
        kind: AccessKind | None = (
            "write" if option in writes else "read" if option in reads else None
        )
        network_option = program == "curl" and option in _CURL_NETWORK_OPTIONS
        if option in options or kind is not None or network_option or option == "--url":
            value = (
                word.part(attached)
                if equals
                else (arguments[index] if index < len(arguments) else None)
            )
            if not equals:
                index += 1
            if value is None:
                continue
            text_value = analysis.value(context, value, location).text
            if network_option:
                connections.append((option, text_value, value.source))
            elif option == "--url":
                operands.append(value)
            if kind is None:
                continue
            if (
                text_value is not None
                and program == "curl"
                and option in ("-d", "--data", "--data-ascii", "--data-binary", "--json")
            ):
                if not text_value.startswith("@"):
                    continue
                value = value.part(text_value[1:])
            if (
                text_value is not None
                and program == "curl"
                and option in ("--data-urlencode", "-F", "--form")
            ):
                if "@" not in text_value:
                    continue
                text_value = text_value.split("@", 1)[1].split(";", 1)[0]
                value = value.part(text_value)
            analysis.access(context, raw, kind, value, glob=False, tier="a")
    if remote_name:
        analysis.access(
            context, raw, "write", Word.literal(".", source=raw.source), glob=False, tier="a"
        )
    endpoints: list[tuple[str, int]] = []
    for word in operands:
        text = analysis.value(context, word, location).text
        if text is None:
            analysis.unresolve("url", word.source, "the address is computed when it runs")
        else:
            add_web_target(analysis, text, word.source)
            endpoint = _download_endpoint(text)
            if endpoint is not None:
                endpoints.append(endpoint)
    for option, text, source in connections:
        _download_connection(analysis, option, text, source, endpoints)
    analysis.tier_b(context, raw, operands)


def add_web_target(analysis: Analysis, text: str, source: str) -> None:
    """Record HTTP URLs and other network hosts, including scheme-less host names."""
    if text.lower().startswith(("http://", "https://")):
        analysis.add_url(text, source)
        return
    if text.lower().startswith("file://"):
        return  # The caller's path analysis handles file URLs.
    if "://" in text:
        if not add_network_target(analysis, text, source):
            analysis.unresolve("url", source, "the address cannot be resolved before it runs")
        return
    if _SCHEMELESS.fullmatch(text):
        analysis.add_url("http://" + text, source)
    else:
        analysis.unresolve("url", source, "the address cannot be resolved before it runs")


# host[:port][/path], including single-label intranet names.
_SCHEMELESS = re.compile(
    r"(?:[^@/\\\s]+@)?(?:\[[0-9A-Fa-f:.]+\]|[\w-]+(?:\.[\w-]+)*\.?)"
    r"(?::\d{1,5})?(?:[/?#]\S*)?",
    re.IGNORECASE,
)


_CURL_NETWORK_OPTIONS = frozenset(
    {
        "-x", "--proxy", "--preproxy", "--proxy1.0", "--socks4", "--socks4a",
        "--socks5", "--socks5-hostname", "--connect-to", "--resolve",
    }
)  # fmt: skip


_DEFAULT_PORTS = {
    "http": 80,
    "https": 443,
    "ws": 80,
    "wss": 443,
    "ftp": 21,
    "ftps": 990,
    "ssh": 22,
    "sftp": 22,
    "scp": 22,
    "gopher": 70,
    "gophers": 70,
    "telnet": 23,
    "dict": 2628,
    "imap": 143,
    "imaps": 993,
    "ldap": 389,
    "ldaps": 636,
    "mqtt": 1883,
    "pop3": 110,
    "pop3s": 995,
    "rtsp": 554,
    "smb": 445,
    "smbs": 445,
    "smtp": 25,
    "smtps": 465,
    "tftp": 69,
}


def _download_endpoint(text: str) -> tuple[str, int] | None:
    try:
        parsed = urlsplit(text if "://" in text else "http://" + text)
        port = parsed.port or _DEFAULT_PORTS.get(parsed.scheme.lower())
        if parsed.hostname and port is not None:
            return parsed.hostname, port
    except ValueError:
        pass  # add_web_target already marks unresolvable targets.
    return None


def _download_connection(
    analysis: Analysis,
    option: str,
    text: str | None,
    source: str,
    endpoints: Sequence[tuple[str, int]],
) -> None:
    """Proxy endpoints and curl's host/port routing overrides are separate connections."""
    if text is None:
        analysis.unresolve("url", source, "the address is computed when it runs")
        return
    if not text:
        return  # An empty proxy disables proxying.
    routed: list[tuple[str, int]] = []
    if option in ("--connect-to", "--resolve"):
        # Colons within bracketed IPv6 addresses are not field separators.
        fields = re.split(r":(?![^\[]*\])", text)
        if option == "--connect-to" and len(fields) == 4:
            targets = [fields[2]] if fields[2] else []
            for host, port in endpoints:
                if fields[0] and fields[0].strip("[]").lower() != host.lower():
                    continue
                if fields[1] and fields[1] != str(port):
                    continue
                if fields[3] and not fields[3].isdigit():
                    analysis.unresolve(
                        "url", source, "the address cannot be resolved before it runs"
                    )
                    return
                routed.append((fields[2] or host, int(fields[3]) if fields[3] else port))
        elif option == "--resolve" and text.startswith("-") and len(fields) == 2:
            targets = []  # Remove a DNS-cache entry; the URL still supplies its host.
        elif option == "--resolve" and len(fields) == 3:
            targets = fields[2].split(",")
            if not fields[1].isdigit():
                analysis.unresolve("url", source, "the address cannot be resolved before it runs")
                return
            routed.extend((target, int(fields[1])) for target in targets)
        else:
            analysis.unresolve("url", source, "the address cannot be resolved before it runs")
            return
    else:
        targets = [text]
    for target in targets:
        if not add_network_target(analysis, target, source, bare=True):
            analysis.unresolve("url", source, "the address cannot be resolved before it runs")
    for host, port in routed:
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        # Preserve the connection port so URL checks protect vBot's own server,
        # also when DNS or connect-to replaces the hostname written in its URL.
        analysis.add_url(f"http://{host}:{port}/", source)


_CURL_WRITES = frozenset(
    {
        "-o",
        "--output",
        "-c",
        "--cookie-jar",
        "-D",
        "--dump-header",
        "--trace",
        "--trace-ascii",
        "--output-dir",
        "--stderr",
        "--etag-save",
        "--hsts",
        "--alt-svc",
    }
)
_CURL_READS = frozenset(
    {
        "-T",
        "--upload-file",
        "-K",
        "--config",
        "-d",
        "--data",
        "--data-ascii",
        "--data-binary",
        "--data-urlencode",
        "--json",
        "-F",
        "--form",
        "--cacert",
        "--cert",
        "--key",
        "--netrc-file",
        "-b",
        "--cookie",
    }
)
_WGET_WRITES = frozenset(
    {
        "-O",
        "--output-document",
        "-P",
        "--directory-prefix",
        "-o",
        "--output-file",
        "-a",
        "--append-output",
        "--save-cookies",
    }
)
_WGET_READS = frozenset(
    {"-i", "--input-file", "--load-cookies", "--post-file", "--body-file", "--ca-certificate"}
)
# Short options differ even when both programs accept them: wget -r is
# recursive (no value), curl -r consumes a range, and wget -O consumes a path.
_WGET_VALUES = frozenset(
    {
        "-A", "-B", "-D", "-e", "-I", "-l", "-Q", "-R", "-t", "-T", "-U", "-w", "-X",
        "--header", "--method", "--user", "--user-agent", "--referer", "--wait",
        "--connect-timeout", "--tries", "--timeout", "--password", "--quota", "--level",
    }
)  # fmt: skip
_CURL_VALUES = frozenset(
    {
        "-H",
        "--header",
        "--data-raw",
        "--form-string",
        "-X",
        "--request",
        "-u",
        "--user",
        "-A",
        "--user-agent",
        "-e",
        "--referer",
        "-m",
        "--max-time",
        "-x",
        "--proxy",
        "-w",
        "--write-out",
        "-r",
        "--range",
        "--connect-timeout",
        "--retry",
        "-U",
        "--proxy-user",
        "--resolve",
        "-t",
        "--tries",
        "-T",
        "--timeout",
        "--password",
        "-Q",
        "--quota",
        "-l",
        "--level",
    }
)


def _handle_acl(
    analysis: Analysis,
    context: Context,
    raw: RawCommand,
    name: str,
    arguments: Sequence[Word],
    fed: bool,
) -> None:
    """icacls and attrib: the files they change; switches, their values and flags are no paths."""
    location = analysis.first(context, raw)
    icacls = name.lower() == "icacls"
    texts = [analysis.value(context, word, location).text for word in arguments]
    recursive = any((text or "").lower() in ("/t", "/s") for text in texts)
    index = 0
    files = 0
    while index < len(arguments):
        word, text = arguments[index], texts[index]
        index += 1
        lowered = (text or "").lower()
        if icacls and lowered in ("/save", "/restore") and index < len(arguments):
            kind: AccessKind = "write" if lowered == "/save" else "read"
            analysis.access(context, raw, kind, arguments[index], glob=False, tier="a")
            index += 1
            continue
        if icacls and lowered.split(":", 1)[0] in _ICACLS_VALUES:
            index += 1
            continue
        if text is not None and (
            text.startswith(("/", "+")) or (text.startswith("-") and not icacls)
        ):
            continue
        if icacls and files:
            continue  # icacls names one file or folder; later words are values
        files += 1
        # attrib /s and icacls /t apply the name in every subfolder.
        analysis.access(
            context,
            raw,
            "write",
            word,
            glob=True,
            tier="a",
            subtree=recursive,
            every_depth=recursive,
        )


_ICACLS_VALUES = frozenset(
    {"/grant", "/deny", "/remove", "/setintegritylevel", "/setowner", "/findsid", "/substitute"}
)


# git -------------------------------------------------------------------------

# Subcommands that change the repository they work in (its worktree or .git).
_GIT_WRITES = frozenset(
    {
        "add", "am", "apply", "bisect", "checkout", "checkout-index", "cherry-pick", "clean",
        "clone", "commit", "fetch", "filter-branch", "format-patch", "gc", "init", "maintenance",
        "merge", "mv", "notes", "prune", "pull", "read-tree", "rebase", "repack", "replace",
        "reset", "restore", "revert", "rm", "sparse-checkout", "stash", "submodule", "switch",
        "update-index", "worktree", "branch", "tag", "update-ref", "symbolic-ref", "reflog",
        "remote", "config", "push", "lfs", "hash-object", "stage",
    }
)  # fmt: skip
_GIT_REMOTES = frozenset({"clone", "fetch", "pull", "push", "ls-remote", "remote", "submodule"})
_GIT_CLONE_VALUES = frozenset(
    {
        "-b", "--branch", "-o", "--origin", "--depth", "--reference", "--reference-if-able",
        "-c", "--config", "--template", "--separate-git-dir", "-u", "--upload-pack", "-j",
        "--jobs", "--filter", "--shallow-since", "--shallow-exclude", "--bundle-uri",
        "--server-option", "--ref-format",
    }
)  # fmt: skip
_GIT_INIT_VALUES = frozenset(
    {
        "--template",
        "--separate-git-dir",
        "-b",
        "--initial-branch",
        "--object-format",
        "--ref-format",
    }
)
_GIT_OUTPUTS = frozenset({"-o", "--output", "--output-directory"})
# [user@]host:path, as git, scp and rsync name a remote.
_SCP_TARGET = re.compile(r"^(?:[^@/\\\s:]+@)?(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9][\w.-]*):(?!//)")
_NETWORK_URL = re.compile(
    r"^(?!file://)[A-Za-z][A-Za-z0-9+.-]*://(?:[^@/]+@)?"
    r"(\[[0-9A-Fa-f:.]+\]|[^:/?#]+)",
    re.IGNORECASE,
)


def handle_git(
    analysis: Analysis,
    context: Context,
    raw: RawCommand,
    name: str,
    arguments: Sequence[Word],
    fed: bool,
) -> None:
    """git after its global options: what it changes and reads, clone targets, remote hosts."""
    location = analysis.first(context, raw)
    texts = [analysis.value(context, word, location).text for word in arguments]
    subcommand = (texts[0] or "") if texts else ""
    rest = list(zip(arguments[1:], texts[1:], strict=True))
    writing = git_writes(texts)
    _git_metadata.environment_paths(analysis, context, raw, writing=writing)
    if _git_metadata.handle_files(
        analysis, context, raw, subcommand, arguments[1:], texts[1:], writing=writing
    ):
        return
    operands = _operands(rest, _GIT_CLONE_VALUES | _GIT_INIT_VALUES | _GIT_OUTPUTS)
    consumed: set[int] = set()
    if subcommand in _GIT_REMOTES:
        for word, text in operands:
            if text is not None and add_network_target(analysis, text, word.source):
                consumed.add(id(word))
    if subcommand == "clone":
        remote = operands[0] if operands else None
        targets = operands[1:]
        if targets:
            analysis.access(
                context, raw, "write", targets[0][0], glob=False, tier="a", subtree=True
            )
            consumed.add(id(targets[0][0]))
        else:
            folder = _repository_name(remote[1] if remote is not None else None)
            analysis.access(
                context,
                raw,
                "write",
                Word.literal(folder or ".", source=raw.source),
                glob=False,
                tier="a",
                subtree=folder is not None,
            )
        if remote is not None and remote[1] is not None and _is_local(remote[1]):
            analysis.access(context, raw, "read", remote[0], glob=False, tier="a", subtree=True)
            consumed.add(id(remote[0]))
    elif subcommand == "init":
        target = operands[0][0] if operands else Word.literal(".", source=raw.source)
        analysis.access(context, raw, "write", target, glob=False, tier="a")
        consumed.update(id(word) for word, _ in operands[:1])
    elif subcommand == "worktree" and operands and operands[0][1] == "add" and len(operands) > 1:
        analysis.access(context, raw, "write", operands[1][0], glob=False, tier="a", subtree=True)
        consumed.add(id(operands[1][0]))
    else:
        if writing:
            consumed |= _git_files.changed_files(analysis, context, raw, subcommand, rest)
        consumed |= _git_files.read_files(analysis, context, raw, subcommand, rest)
    consumed |= _output_values(analysis, context, raw, rest, _GIT_OUTPUTS)
    analysis.tier_b(context, raw, [word for word in arguments[1:] if id(word) not in consumed])


def git_writes(arguments: Sequence[str | None]) -> bool:
    """Whether the git subcommand after the global options changes its repository."""
    if not arguments:
        return False
    subcommand = arguments[0] or ""
    return _git_metadata.writes(subcommand, arguments[1:], default=subcommand in _GIT_WRITES)


def _repository_name(remote: str | None) -> str | None:
    """The folder ``git clone <remote>`` creates (``https://x/y.git`` -> ``y``)."""
    if not remote:
        return None
    name = re.split(r"[\\/:]", remote.rstrip("\\/"))[-1]
    name = name.removesuffix(".git")
    return name if name and name not in (".", "..") else None


def _is_local(text: str) -> bool:
    if "://" in text:
        return False
    return _SCP_TARGET.match(text) is None or re.match(r"^[A-Za-z]:", text) is not None


# Programs that reach other hosts ----------------------------------------------

_SSH_VALUES = frozenset(
    {
        "-b", "-c", "-D", "-E", "-e", "-F", "-I", "-i", "-J", "-L", "-l", "-m", "-O", "-o",
        "-p", "-P", "-Q", "-R", "-S", "-W", "-w", "-B",
    }
)  # fmt: skip
_SSH_READS = frozenset({"-F", "-i"})


def handle_remote_shell(
    analysis: Analysis,
    context: Context,
    raw: RawCommand,
    name: str,
    arguments: Sequence[Word],
    fed: bool,
) -> None:
    """ssh, sftp, telnet, mosh: the host is the first operand; key and config files are reads."""
    location = analysis.first(context, raw)
    index = 0
    consumed: set[int] = set()
    while index < len(arguments):
        word = arguments[index]
        text = analysis.value(context, word, location).text
        index += 1
        if text is None:
            continue
        if text.startswith("-") and len(text) >= 2:
            option = text[:2]
            if option in _SSH_VALUES:
                value = (
                    word.part(text[2:])
                    if len(text) > 2
                    else (arguments[index] if index < len(arguments) else None)
                )
                if len(text) == 2:
                    index += 1
                if value is not None:
                    consumed.add(id(value))
                    if option in _SSH_READS:
                        analysis.access(context, raw, "read", value, glob=False, tier="a")
                    elif option == "-J":
                        for hop in (analysis.value(context, value, location).text or "").split(","):
                            add_network_target(analysis, hop, word.source, bare=True)
            continue
        add_network_target(analysis, text, word.source, bare=True)
        consumed.add(id(word))
        break
    analysis.tier_b(context, raw, [word for word in arguments if id(word) not in consumed])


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


# Programs that write where an option says -----------------------------------


def handle_python(
    analysis: Analysis,
    context: Context,
    raw: RawCommand,
    name: str,
    arguments: Sequence[Word],
    fed: bool,
) -> None:
    """python: the script it runs is a read; known ``-m`` modules record their writes."""
    location = analysis.first(context, raw)
    index = 0
    while index < len(arguments):
        word = arguments[index]
        text = analysis.value(context, word, location).text
        if text is None:
            analysis.unresolve("command", raw.source, "Python's entry point is computed at runtime")
            return
        if text == "--check-hash-based-pycs":
            index += 2
            continue
        option = PYTHON_SHORT_VALUE_OPTION.fullmatch(text)
        if option is not None and option[1] in ("W", "X"):
            index += 1 if option[2] else 2
            continue
        if option is not None and option[1] == "c":
            analysis.unresolve(
                "inline_code",
                raw.source,
                "the command runs inline Python code",
                hint="Use python --version to check Python, python -m pip show PACKAGE for "
                "package metadata, or python -m json.tool FILE to read and validate JSON. "
                "For a syntax check, use python -m py_compile FILE. If its folder is read-only, "
                "compile a copy in a writable folder. For other tasks, use a Tool or shell "
                "command whose access can be checked.",
            )
            return
        if option is not None:
            attached = option[2]
            module_word = (
                word.part(attached)
                if attached
                else (arguments[index + 1] if index + 1 < len(arguments) else None)
            )
            rest = arguments[index + (1 if attached else 2) :]
            module = (
                None if module_word is None else analysis.value(context, module_word, location).text
            )
            if module is not None:
                _handle_python_module(analysis, context, raw, module.lower(), rest)
                return
            if module_word is not None:
                analysis.unresolve(
                    "command", raw.source, "Python's module name is computed at runtime"
                )
            return
        if text == "--":
            if index + 1 < len(arguments):
                analysis.access(context, raw, "read", arguments[index + 1], glob=False, tier="a")
            analysis.tier_b(context, raw, arguments[index + 2 :])
            return
        if text.startswith("-") and text != "-":
            index += 1
            continue
        if text != "-":
            analysis.access(context, raw, "read", word, glob=False, tier="a")
        analysis.tier_b(context, raw, arguments[index + 1 :])
        return
    analysis.tier_b(context, raw, arguments[index:])


_COMPILEALL_LONG_VALUES = frozenset({"--workers", "--invalidation-mode"})
_COMPILEALL_SHORT_VALUE_LETTERS = frozenset("rdspxijoe")


def _has_help_flag(pairs: Sequence[tuple[Word, str | None]]) -> bool:
    for _, text in pairs:
        if text == "--":
            return False
        if text in ("-h", "--help"):
            return True
    return False


def _expands_glob(context: Context, word: Word, text: str) -> bool:
    if context.shell == "bash":
        return word.glob and _paths.has_glob(text, brace=True)
    return context.shell == "powershell" and word.glob and _paths.has_glob(text, brace=False)


def _handle_python_module(
    analysis: Analysis,
    context: Context,
    raw: RawCommand,
    module: str,
    rest: Sequence[Word],
) -> None:
    location = analysis.first(context, raw)
    pairs = [(item, analysis.value(context, item, location).text) for item in rest]
    if module in VENV_MODULES:
        operands = _operands(pairs, frozenset({"-p", "--python", "--prompt"}))
        for operand, _ in operands:
            analysis.access(context, raw, "write", operand, glob=False, tier="a", subtree=True)
        return
    if module == "py_compile":
        if _has_help_flag(pairs):
            return
        for operand, text in _operands(pairs, frozenset()):
            if text == "-":
                analysis.unresolve(
                    "path_write", raw.source, "py_compile reads target paths from standard input"
                )
            elif text is None:
                analysis.access(context, raw, "write", operand, glob=False, tier="a")
            elif _expands_glob(context, operand, text):
                for path, source in analysis.access(
                    context, raw, "read", operand, glob=False, tier="a"
                ):
                    analysis.add("write", path, source, subtree=True)
            else:
                for path, source in analysis.access(
                    context, raw, "read", operand, glob=False, tier="a"
                ):
                    analysis.add("write", path.parent / "__pycache__", source, subtree=True)
        return
    if module == "compileall":
        if _has_help_flag(pairs):
            return
        _handle_compileall(analysis, context, raw, pairs)
        return
    if module in ("zipfile", "tarfile"):
        if _has_help_flag(pairs):
            return
        _handle_python_archive(analysis, context, raw, module, pairs)
        return
    if module in ("json.tool", "json"):
        if _has_help_flag(pairs):
            return
        operands = _operands(pairs, frozenset({"--indent"}))
        if operands and operands[0][1] != "-":
            analysis.access(context, raw, "read", operands[0][0], glob=False, tier="a")
        if len(operands) >= 2 and operands[1][1] != "-":
            analysis.access(context, raw, "write", operands[1][0], glob=False, tier="a")
        return
    if module == "ensurepip":
        if _has_help_flag(pairs):
            return
        analysis.unresolve("path_write", raw.source, "ensurepip modifies the Python installation")
        return
    program_outputs(analysis, context, raw, module, rest)


def _handle_compileall(
    analysis: Analysis,
    context: Context,
    raw: RawCommand,
    pairs: Sequence[tuple[Word, str | None]],
) -> None:
    location = analysis.first(context, raw)
    legacy = False
    list_files: list[Word] = []
    operands: list[tuple[Word, str | None]] = []
    index = 0
    ended = False
    while index < len(pairs):
        word, text = pairs[index]
        index += 1
        if not ended and text == "--":
            ended = True
            continue
        if not ended and text is not None and text.startswith("-") and text != "-":
            if text.startswith("--"):
                if "=" not in text and text in _COMPILEALL_LONG_VALUES:
                    index += 1
                continue
            for pos, letter in enumerate(text[1:], start=1):
                if letter == "b":
                    legacy = True
                elif letter in _COMPILEALL_SHORT_VALUE_LETTERS:
                    attached = text[pos + 1 :]
                    value_word = (
                        word.part(attached)
                        if attached
                        else (pairs[index][0] if index < len(pairs) else None)
                    )
                    if not attached:
                        index += 1
                    if letter == "i" and value_word is not None:
                        list_files.append(value_word)
                    break
            continue
        operands.append((word, text))
    for list_file in list_files:
        if analysis.value(context, list_file, location).text != "-":
            analysis.access(context, raw, "read", list_file, glob=False, tier="a")
        analysis.unresolve(
            "path_write", raw.source, "compileall reads target paths from a list file"
        )
    if not operands and not list_files:
        analysis.unresolve(
            "path_write", raw.source, "compileall without targets writes across sys.path"
        )
        return
    for operand, text in operands:
        if text is None:
            analysis.access(context, raw, "write", operand, glob=False, tier="a", subtree=True)
        elif _expands_glob(context, operand, text):
            for path, source in analysis.access(
                context, raw, "read", operand, glob=False, tier="a"
            ):
                analysis.add("write", path, source, subtree=True)
        elif text.lower().endswith(".py"):
            for path, source in analysis.access(
                context, raw, "read", operand, glob=False, tier="a"
            ):
                if legacy:
                    analysis.add("write", path.with_suffix(".pyc"), source)
                else:
                    analysis.add("write", path.parent / "__pycache__", source, subtree=True)
        else:
            analysis.access(context, raw, "write", operand, glob=False, tier="a", subtree=True)


def _handle_python_archive(
    analysis: Analysis,
    context: Context,
    raw: RawCommand,
    module: str,
    pairs: Sequence[tuple[Word, str | None]],
) -> None:
    mode: str | None = None
    args: list[Word] = []
    index = 0
    while index < len(pairs):
        word, text = pairs[index]
        index += 1
        if text is not None and text.startswith("-") and text != "-":
            option, equals, attached = text.partition("=")
            if option in ("--metadata-encoding", "--filter"):
                if not equals:
                    index += 1
                continue
            if option in ("-v", "--verbose"):
                continue
            if option in ("-c", "--create", "-e", "--extract", "-l", "--list", "-t", "--test"):
                mode = option
                if equals:
                    args.append(word.part(attached))
                continue
            if len(text) > 2 and text[:2] in ("-c", "-e", "-l", "-t"):
                mode = text[:2]
                args.append(word.part(text[2:]))
                continue
            continue
        args.append(word)
    if mode in ("-c", "--create") and args:
        analysis.access(context, raw, "write", args[0], glob=False, tier="a")
        for source in args[1:]:
            analysis.access(context, raw, "read", source, glob=False, tier="a", subtree=True)
    elif mode in ("-e", "--extract") and args:
        analysis.access(context, raw, "read", args[0], glob=False, tier="a")
        targets = args[1:] or (
            [Word.literal(".", source=raw.source)] if module == "tarfile" else []
        )
        for target in targets:
            analysis.access(context, raw, "write", target, glob=False, tier="a", subtree=True)
    elif mode in ("-l", "--list", "-t", "--test") and args:
        analysis.access(context, raw, "read", args[0], glob=False, tier="a")


def _handle_node(
    analysis: Analysis,
    context: Context,
    raw: RawCommand,
    name: str,
    arguments: Sequence[Word],
    fed: bool,
) -> None:
    location = analysis.first(context, raw)
    skip_value = False
    test_runner = False
    entries: Sequence[Word] = ()
    for index, word in enumerate(arguments):
        if skip_value:
            skip_value = False
            continue
        text = analysis.value(context, word, location).text
        if text is None:
            analysis.unresolve("command", raw.source, "Node's entry point is computed at runtime")
            return
        if index == 0 and text == "inspect":
            analysis.unresolve("command", raw.source, "Node's debugger target cannot be verified")
            return
        if text == "--":
            entries = arguments[index + 1 :]
            break
        if text == "-" or not text.startswith("-"):
            entries = () if text == "-" else arguments[index:]
            break
        if text == "--test":
            test_runner = True
            continue
        option = text.partition("=")[0]
        if option in ("--eval", "--print") or re.match(r"^-[ep]", option):
            analysis.unresolve(
                "inline_code",
                raw.source,
                "the command runs inline JavaScript code",
                hint="Use node --version to check Node. For package exports, inspect the "
                "package metadata or source with your file Tools. For other tasks, use a "
                "Tool or shell command whose access can be checked.",
            )
            return
        takes_value = option in {
            "-r",
            "--require",
            "--import",
            "--loader",
            "--experimental-loader",
            "--env-file",
            "--env-file-if-exists",
            "--input-type",
            "--test-name-pattern",
            "--test-skip-pattern",
            "--test-concurrency",
            "--test-timeout",
            "--test-isolation",
        }
        skip_value = takes_value and "=" not in text
        if not takes_value and text not in {
            "--no-warnings",
            "--trace-warnings",
            "--enable-source-maps",
            "--check",
            "-c",
            "--help",
            "-h",
            "--version",
            "-v",
            "--v8-options",
            "--completion-bash",
            "--no-deprecation",
            "--trace-deprecation",
            "--trace-uncaught",
            "--trace-exit",
            "--use-strict",
            "--experimental-vm-modules",
            "--experimental-strip-types",
            "--no-experimental-strip-types",
        }:
            # Another option can consume the next word or select a different entry mode.
            analysis.unresolve(
                "command",
                raw.source,
                "Node's options do not identify a verifiable entry point",
                hint="Use an explicit entry point and options the permission check can interpret.",
            )
            return
    if test_runner:
        # Discovery can descend into a directory, and every positional input is a target.
        roots = entries or [Word.literal(".", source=raw.source)]
        listing = analysis.resolve_listing(context, raw, roots, recursive=False)
        if listing.roots is None:
            analysis.unresolve(
                "path_read", raw.source, "Node's test targets are computed at runtime"
            )
        else:
            for path, source, pattern in listing.roots:
                # Node expands its own test patterns. Cover all descendants of a wildcard root.
                analysis.add(
                    "read",
                    path,
                    source,
                    subtree=True,
                    glob="*" if pattern else None,
                    enumerated=True,
                )
    elif entries:
        analysis.access(context, raw, "read", entries[0], glob=False, tier="a")
    program_outputs(analysis, context, raw, name, arguments)


def program_outputs(
    analysis: Analysis,
    context: Context,
    raw: RawCommand,
    name: str,
    arguments: Sequence[Word],
) -> None:
    """A program without a spec: its ``OUTPUT_OPTIONS`` are writes, the rest tier B mentions."""
    options = OUTPUT_OPTIONS.get(name, frozenset())
    location = analysis.first(context, raw)
    pairs = [(word, analysis.value(context, word, location).text) for word in arguments]
    consumed = _output_values(analysis, context, raw, pairs, options) if options else set()
    rest = [word for word in arguments if id(word) not in consumed]
    analysis.tier_b(context, raw, rest, mentions=True)


def _output_values(
    analysis: Analysis,
    context: Context,
    raw: RawCommand,
    pairs: Sequence[tuple[Word, str | None]],
    options: frozenset[str],
) -> set[int]:
    """Record the values of *options* as writes; the ids of the words they consumed."""
    consumed: set[int] = set()
    index = 0
    while index < len(pairs):
        word, text = pairs[index]
        index += 1
        if text is None:
            continue
        if text == "--":
            break
        option, equals, attached = text.partition("=")
        value: Word | None = None
        if option in options:
            if equals:
                value = word.part(attached)
            elif index < len(pairs):
                value = pairs[index][0]
                consumed.add(id(value))
                index += 1
        elif text[:2] in options and text[:2] in ATTACHED_OUTPUT_OPTIONS and len(text) > 2:
            value = word.part(text[2:])
        if value is not None:
            consumed.add(id(word))
            # Many name a folder the program fills (pip --target, dotnet -o).
            analysis.access(context, raw, "write", value, glob=False, tier="a", subtree=True)
    return consumed


def _operands(
    pairs: Sequence[tuple[Word, str | None]], values: frozenset[str]
) -> list[tuple[Word, str | None]]:
    """The operands among *pairs*, skipping options and the values of *values*."""
    operands: list[tuple[Word, str | None]] = []
    index = 0
    ended = False
    while index < len(pairs):
        word, text = pairs[index]
        index += 1
        if not ended and text == "--":
            ended = True
            continue
        if not ended and text is not None and text.startswith("-") and text != "-":
            if "=" not in text and text in values:
                index += 1
            continue
        operands.append((word, text))
    return operands


def _handle_script_editor(
    analysis: Analysis,
    context: Context,
    raw: RawCommand,
    name: str,
    arguments: Sequence[Word],
    fed: bool,
) -> None:
    """perl and ruby: ``-i`` edits the file operands in place, as ``sed -i`` does.

    Without ``-e`` the first operand is the script, which they read; the other
    words are mentions as for any program without a spec.
    """
    location = analysis.first(context, raw)
    in_place = False
    code = False
    rest: list[Word] = []
    operands: list[Word] = []
    index = 0
    while index < len(arguments):
        word = arguments[index]
        text = analysis.value(context, word, location).text
        index += 1
        if text is None or not text.startswith("-") or text == "-" or operands:
            operands.append(word)
            continue
        if text == "--":
            operands.extend(arguments[index:])
            break
        rest.append(word)
        for position, letter in enumerate(text[1:], start=1):
            if letter == "i":
                in_place = True
                break  # the rest of the bundle is the backup suffix
            if letter in "eE":
                code = True
                if position == len(text) - 1 and index < len(arguments):
                    index += 1  # the code is the next word
                break
            if letter in "IMmxdDCF0l":
                break  # the rest of the bundle is this option's value
    if not code and operands:
        analysis.access(context, raw, "read", operands.pop(0), glob=False, tier="a")
    if in_place:
        for word in operands:
            analysis.access(context, raw, "write", word, glob=True, tier="a")
    else:
        rest += operands
    analysis.tier_b(context, raw, rest, mentions=True)


def _handle_ln(
    analysis: Analysis,
    context: Context,
    raw: RawCommand,
    name: str,
    arguments: Sequence[Word],
    fed: bool,
) -> None:
    """ln [-s] target... link: each target is linked (``Analysis.link``)."""
    location = analysis.first(context, raw)
    pairs = [(word, analysis.value(context, word, location).text) for word in arguments]
    symbolic = any(
        text is not None
        and (text == "--symbolic" or (re.match(r"^-[A-Za-z]+$", text) is not None and "s" in text))
        for _, text in pairs
    )
    folder: Word | None = None
    for index, (word, text) in enumerate(pairs):
        if text in ("-t", "--target-directory") and index + 1 < len(pairs):
            folder = pairs[index + 1][0]
        elif text is not None and text.startswith("--target-directory="):
            folder = word.part(text.partition("=")[2])
    operands = [word for word, _ in _operands(pairs, frozenset({"-t", "--target-directory", "-S"}))]
    if folder is None and len(operands) >= 2:
        folder = operands.pop()
    for target in operands:
        if folder is None:
            text = analysis.value(context, target, location).text or ""
            link = Word.literal(
                re.split(r"[\\/]", text.rstrip("/\\"))[-1] or ".",
                source=raw.source,
                glob=target.glob,
            )
        else:
            link = folder
        analysis.link(context, raw, link, target, hard=not symbolic)


def _handle_forfiles(
    analysis: Analysis,
    context: Context,
    raw: RawCommand,
    name: str,
    arguments: Sequence[Word],
    fed: bool,
) -> None:
    """forfiles /p folder /m mask /s /c command: reads what it finds, runs /c on each."""
    location = analysis.first(context, raw)
    folder: Word | None = None
    mask: Word | None = None
    recursive = False
    index = 0
    while index < len(arguments):
        option = (analysis.value(context, arguments[index], location).text or "").lower()
        index += 1
        if option == "/s":
            recursive = True
        elif option in ("/p", "/m", "/c", "/d"):
            value = arguments[index] if index < len(arguments) else None
            index += 1
            if option == "/c":
                analysis.unresolve(
                    "command",
                    raw.source,
                    "forfiles fills in its /c command for each file it finds when it runs",
                )
            elif option == "/p":
                folder = value
            elif option == "/m":
                mask = value
    target = mask or Word.literal("*", source=raw.source)
    target = relative_to(target, folder or Word.literal(".", source=raw.source))
    analysis.access(
        context, raw, "read", target, glob=True, tier="a", subtree=recursive, every_depth=recursive
    )


HANDLERS: Mapping[str, Handler] = {
    "node": _handle_node,
    "nodejs": _handle_node,
    "docker": handle_docker,
    "forfiles": _handle_forfiles,
    "ln": _handle_ln,
    "perl": _handle_script_editor,
    "ruby": _handle_script_editor,
    "icacls": _handle_acl,
    "attrib": _handle_acl,
    "find": _handle_find,
    "certutil": _handle_certutil,
    "tar": _handle_tar,
    "bsdtar": _handle_tar,
    "dd": _handle_dd,
    "unzip": _handle_unzip,
    "curl": _handle_download,
    "wget": _handle_download,
    "git": handle_git,
    "ssh": handle_remote_shell,
    "sftp": handle_remote_shell,
    "mosh": handle_remote_shell,
    "telnet": handle_remote_shell,
}
# Python interpreters, handled by handle_python.
PYTHONS = re.compile(r"^(?:python[\d.]*w?|py|pythonw)$", re.IGNORECASE)

"""Download destinations, source files and network endpoints for curl, wget and web cmdlets."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from core.permissions.commands._remote import add_network_target
from core.permissions.commands._specs import AccessKind
from core.permissions.commands._syntax import Word

if TYPE_CHECKING:
    from core.permissions.commands._analysis import Analysis
    from core.permissions.commands._handlers import ProgramInvocation


def _handle_download(call: ProgramInvocation) -> None:
    """curl and wget: where downloads land and which files they upload."""
    analysis, raw = call.analysis, call.raw
    arguments = call.arguments
    program = call.name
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
        text = call.text(word)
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
            text_value = call.text(value)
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
            call.path(kind, value)
    if remote_name:
        call.path("write", Word.literal(".", source=raw.source))
    endpoints: list[tuple[str, int]] = []
    for word in operands:
        text = call.text(word)
        if text is None:
            analysis.unresolve("url", word.source, "the address is computed when it runs")
        else:
            add_web_target(analysis, text, word.source)
            endpoint = _download_endpoint(text)
            if endpoint is not None:
                endpoints.append(endpoint)
    for option, text, source in connections:
        _download_connection(analysis, option, text, source, endpoints)
    analysis.tier_b(call.context, raw, operands)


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
                if fields[1] and fields[1].lstrip("0") != str(port):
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

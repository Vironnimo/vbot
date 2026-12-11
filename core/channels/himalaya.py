"""Turn a live mailbox grant into one local command's Himalaya accounts."""

from __future__ import annotations

import json
import secrets
import tempfile
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from core.utils.python_process import python_executable

if TYPE_CHECKING:
    from core.channels.config import ChannelConfig

CONFIG_KEY = "VBOT_HIMALAYA_CONFIG"
type Mailboxes = Callable[[str], tuple[ChannelConfig, ...]]


def mailbox_channels(channels: Iterable[ChannelConfig], agent_id: str) -> tuple[ChannelConfig, ...]:
    return tuple(
        channel
        for channel in channels
        if channel.agent_id == agent_id
        and channel.platform == "email"
        and channel.enabled
        and channel.email is not None
        and channel.email.mailbox_access
    )


def _quote(value: str) -> str:
    # TOML basic strings accept JSON escapes, except surrogate pairs.
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def _server(host: str, port: int) -> str:
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def _account(channel: ChannelConfig, key: str) -> str:
    email = channel.email
    assert email is not None
    # An argv array avoids shell parsing on either host. Neither the file nor
    # the helper command line contains the password, even after a server crash.
    helper = [
        python_executable(),
        "-I",
        "-B",
        "-S",
        "-c",
        "import os,sys;value=os.environ.get(sys.argv[1]);"
        "value or sys.exit('Check the password for Email Channel ' + sys.argv[2] + '.');"
        "sys.stdout.buffer.write(value.encode())",
        key,
        channel.id,
    ]
    password = "[" + ", ".join(map(_quote, helper)) + "]"
    imap = _server(email.imap_host, email.imap_port)
    smtp = _server(email.smtp_host, email.smtp_port)
    starttls = email.smtp_security != "ssl"
    if starttls:
        smtp = "smtp://" + smtp
    username = _quote(email.username or email.address)
    return "\n".join(
        (
            f"[accounts.{_quote(channel.id)}]",
            f"email = {_quote(email.address)}",
            f"imap.server = {_quote(imap)}",
            f"imap.sasl.plain.username = {username}",
            f"imap.sasl.plain.password.command = {password}",
            f"smtp.server = {_quote(smtp)}",
            f"smtp.starttls = {str(starttls).lower()}",
            f"smtp.sasl.plain.username = {username}",
            f"smtp.sasl.plain.password.command = {password}",
        )
    )


@contextmanager
def command_accounts(
    channels: tuple[ChannelConfig, ...], resolve: Callable[[str], str]
) -> Iterator[dict[str, str]]:
    """Lease an isolated config and its command-local password variables."""
    environment: dict[str, str] = {}
    accounts: list[str] = []
    for channel in channels:
        value = resolve(channel.token_env_var)
        key = "VBOT_HIMALAYA_PASSWORD_" + secrets.token_hex(16).upper()
        # Defer the error to the selected account's helper. A broken login
        # must not prevent discovery or access to other granted accounts.
        if value and not any(char in value for char in "\r\n\0"):
            environment[key] = value
        accounts.append(_account(channel, key))
    with tempfile.TemporaryDirectory(
        prefix="vbot-himalaya-", ignore_cleanup_errors=True
    ) as directory:
        config = Path(directory) / "config.toml"
        config.write_text("\n\n".join(accounts) + "\n", encoding="utf-8", newline="\n")
        environment[CONFIG_KEY] = str(config)
        yield environment

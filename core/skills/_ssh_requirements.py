"""Presence-only probes for an SSH Project's executable and environment requirements."""

from __future__ import annotations

import base64
import json
import re
import shlex
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from itertools import batched
from typing import TYPE_CHECKING

from core.skills.requirements import RequirementCheck, RequirementGroup, SkillRequirements

if TYPE_CHECKING:
    from core.computers.ssh import SshDirectory


@dataclass(frozen=True, slots=True)
class SshRequirements:
    present: frozenset[RequirementCheck] = frozenset()
    absent: frozenset[RequirementCheck] = frozenset()


UNCHECKED = SshRequirements()
_CHECKS_PER_BATCH = 128
_MAX_NAME_BYTES = 4096
_ENV_NAME = re.compile(r"[a-zA-Z_][a-zA-Z_0-9]*")
_MARKER = b"vbot-skill-requirements:"

_WINDOWS_PROBE = """
$ErrorActionPreference = 'Stop'
while ($null -ne ($line = [Console]::In.ReadLine())) {
    $inputText = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($line))
    $checks = (ConvertFrom-Json -InputObject $inputText).checks
    $PSModuleAutoLoadingPreference = 'None'
    [Console]::Write('vbot-skill-requirements:')
    foreach ($check in $checks) {
        $name = [string]$check.name
        if ($check.kind -eq 'env') {
            $present = -not [string]::IsNullOrEmpty([Environment]::GetEnvironmentVariable($name))
        } else {
            $literal = [System.Management.Automation.WildcardPattern]::Escape($name)
            $found = Get-Command -Name $literal -CommandType Application -ErrorAction Ignore
            $present = $null -ne $found
        }
        if ($present) { [Console]::Write('1') } else { [Console]::Write('0') }
    }
    [Console]::Out.Flush()
}
exit 0
"""


def _machine_checks(
    requirements: Iterable[SkillRequirements], *, windows: bool
) -> Iterator[RequirementCheck]:
    seen: set[RequirementCheck] = set()
    for requirement in requirements:
        pending = list(requirement.optional)
        if requirement.required is not None:
            pending.append(requirement.required)
        while pending:
            node = pending.pop()
            if isinstance(node, RequirementGroup):
                pending.extend(reversed(node.children))
            elif (
                node.kind != "skill"
                and node not in seen
                and len(node.name.encode("utf-8", errors="surrogatepass")) <= _MAX_NAME_BYTES
                and node.name.isprintable()
                and not (
                    windows
                    and node.kind == "binary"
                    and node.name.replace("\\", "/").startswith("//")
                )
                and (
                    node.kind != "env"
                    or (windows and "=" not in node.name)
                    or _ENV_NAME.fullmatch(node.name)
                )
            ):
                seen.add(node)
                yield node


def _batch_request(checks: Sequence[RequirementCheck], *, windows: bool) -> bytes:
    if windows:
        # PowerShell 5.1 may decode redirected stdin using the OEM code page.
        # Names are data to the static script; the transport uses only ASCII.
        data = {"checks": [{"kind": check.kind, "name": check.name} for check in checks]}
        return base64.b64encode(json.dumps(data).encode()) + b"\n"
    statements = ["printf 'vbot-skill-requirements:'"]
    for check in checks:
        if check.kind == "env":
            # compgen lists exported names; expansion only tests nonemptiness.
            # The name has passed the shell identifier check.
            predicate = f"compgen -e -X '!{check.name}' >/dev/null && [[ -n ${{{check.name}-}} ]]"
        else:
            predicate = f"type -P -- {shlex.quote(check.name)} >/dev/null"
        statements.append(f"if {predicate}; then printf 1; else printf 0; fi")
    return ("\n".join(statements) + "\n").encode()


def probe_requirements(
    directory: SshDirectory, requirements: Iterable[SkillRequirements]
) -> SshRequirements:
    """Check each name once, in bounded frames on a single timed connection."""
    from core.computers._ssh_process import open_ssh

    windows = directory.platform == "windows"
    batches = batched(
        _machine_checks(requirements, windows=windows), _CHECKS_PER_BATCH, strict=False
    )
    batch = next(batches, ())
    if not batch:
        return UNCHECKED
    present: set[RequirementCheck] = set()
    absent: set[RequirementCheck] = set()
    try:
        command = _WINDOWS_PROBE if windows else "exec bash -s"
        with open_ssh(directory.shell_argv(command), timeout=15) as channel:
            while batch:
                payload = _batch_request(batch, windows=windows)
                while payload:
                    written = channel.send(payload)
                    if written <= 0:
                        return UNCHECKED
                    payload = payload[written:]
                size = len(_MARKER) + len(batch)
                reply = bytearray()
                while len(reply) < size:
                    reply.extend(channel.recv(size - len(reply)))
                if not reply.startswith(_MARKER):
                    return UNCHECKED
                for check, bit in zip(batch, reply[len(_MARKER) :], strict=True):
                    if bit == ord("1"):
                        present.add(check)
                    elif bit == ord("0"):
                        absent.add(check)
                    else:
                        return UNCHECKED
                batch = next(batches, ())
            channel.close()
            if channel.read(1) or channel.process.wait() != 0:
                return UNCHECKED
    except OSError, ValueError:
        return UNCHECKED
    return SshRequirements(frozenset(present), frozenset(absent))

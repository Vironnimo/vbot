"""PowerShell's console host adapter and its disposable compiled-assembly cache.

The C# host (``_powershell_host.cs``) remains owned by the shell runner, and so
do the checks and guarded cmdlets it compiles with it (``_powershell.py``,
Prepare and Guards): compiled, a check walks the command without a script block
call for each node. Loading its compiled bytes avoids
compiler initialization and its allocations in every command process. Cache
failures must not change a command's execution, output or status; in-memory compilation is
the fallback. No cache data is part of the installation or canonical data store.
"""

from __future__ import annotations

import base64
import functools
import hashlib
from pathlib import Path

# The C# source, read by each shell from this file: inline it would push the
# bootstrap past the 32,767 characters Windows allows a command line.
HOST_SOURCE_PATH = Path(__file__).with_name("_powershell_host.cs")


def cache_directory(home: Path) -> Path:
    """Executable host code shared by the Windows shells of this user."""
    return home / ".cache" / "vbot-powershell-host"


_CMDLET_REFERENCES = r"""$cmdlets = @(
        (Get-Command Microsoft.PowerShell.Management\Get-Location
            ).ImplementingType.Assembly.Location
        (Get-Command Microsoft.PowerShell.Utility\Out-File
            ).ImplementingType.Assembly.Location
        [psobject].Assembly.Location
        'netstandard', 'System.Runtime', 'System.Collections', 'System.Linq', 'System.Console',
        'System.Runtime.Extensions', 'System.Runtime.InteropServices', 'System.ObjectModel',
        'System.Text.RegularExpressions', 'System.Threading', 'System.Diagnostics.StackTrace'
    )"""


# A cache hit needs neither the source nor the cmdlet references: the server
# hashes the source once, and only a miss reads and compiles it. A miss whose
# source no longer has that hash (replaced while the server runs) compiles it in
# memory and publishes nothing under the old key.
# One bounded, checksummed entry is published atomically, never a DLL/receipt pair.
# Loading bytes leaves no file locked and uses the actual shell's dependencies.
# The runtime key includes module ids: a patch-level assembly replacement must
# invalidate the entry even when its public assembly version did not change.
_LOAD_HOST = r"""& {
    $ErrorActionPreference = 'Stop'
    $source = $null
    $cmdlets = $null
    $compile = {
        if ($null -eq $source) { $source = [IO.File]::ReadAllText({source_path}) }
        # The assemblies of the file cmdlets the guards extend.
        # Naming one reference drops Add-Type's default ones, so all are named.
        if ($null -eq $cmdlets) {
            {cmdlet_references}
        }
    }
    $root = {cache_dir}
    $hash = [System.Security.Cryptography.SHA256]::Create()
    $loaded = $false
    $lock = $null
    $compiled = $null
    $staged = $null
    try {
        $identity = {source_hash} + '|' +
            $PSVersionTable.PSVersion + '|' + $PSHOME + '|' +
            [System.Management.Automation.PSObject].Assembly.ManifestModule.ModuleVersionId + '|' +
            [object].Assembly.ManifestModule.ModuleVersionId
        $key = [BitConverter]::ToString($hash.ComputeHash(
            [Text.Encoding]::UTF8.GetBytes($identity))).Replace('-', '').ToLowerInvariant()
        $path = [IO.Path]::Combine($root, 'v1-' + $key + '.bin')
        $load = {
            try {
                $stream = [IO.File]::Open($path, 'Open', 'Read', 'ReadWrite, Delete')
                try {
                    $length = $stream.Length
                    if ($length -le 32 -or $length -gt 1MB) { return $false }
                    $entry = [byte[]]::new($length)
                    $offset = 0
                    while ($offset -lt $length) {
                        $read = $stream.Read($entry, $offset, $length - $offset)
                        if ($read -eq 0) { return $false }
                        $offset += $read
                    }
                } finally { $stream.Dispose() }
                $bytes = [byte[]]::new($length - 32)
                [Array]::Copy($entry, 32, $bytes, 0, $bytes.Length)
                if ([Convert]::ToBase64String($entry, 0, 32) -cne
                    [Convert]::ToBase64String($hash.ComputeHash($bytes))) { return $false }
                $assembly = [Reflection.Assembly]::Load($bytes)
                return [System.Management.Automation.Host.PSHost].IsAssignableFrom(
                    $assembly.GetType('VBotPowerShellHost', $true))
            } catch { return $false }
        }
        if (& $load) { return }
        $null = [IO.Directory]::CreateDirectory($root)
        $wait = [Diagnostics.Stopwatch]::StartNew()
        while ($null -eq $lock) {
            try { $lock = [IO.File]::Open($path + '.lock', 'OpenOrCreate', 'ReadWrite', 'None') }
            catch [IO.IOException] {
                # Only Windows sharing/lock violations mean another builder.
                if (($_.Exception.GetBaseException().HResult -band 0xffff) -notin 32, 33 -or
                    $wait.ElapsedMilliseconds -ge 3000) { throw }
                [Threading.Thread]::Sleep(20)
            }
        }
        if (& $load) { return }
        . $compile
        if ([Convert]::ToBase64String($hash.ComputeHash(
            [Text.Encoding]::UTF8.GetBytes($source))) -cne {source_hash}) { throw 'source changed' }
        $name = [Guid]::NewGuid().ToString('N')
        $compiled = [IO.Path]::Combine($root, $name + '.dll')
        Add-Type -TypeDefinition $source -ReferencedAssemblies $cmdlets `
            -OutputAssembly $compiled -ErrorAction Stop
        $bytes = [IO.File]::ReadAllBytes($compiled)
        $null = [Reflection.Assembly]::Load($bytes)
        $loaded = $true
        $entry = [byte[]]::new(32 + $bytes.Length)
        [Array]::Copy($hash.ComputeHash($bytes), 0, $entry, 0, 32)
        [Array]::Copy($bytes, 0, $entry, 32, $bytes.Length)
        $staged = [IO.Path]::Combine($root, $name + '.tmp')
        [IO.File]::WriteAllBytes($staged, $entry)
        [IO.File]::Move($staged, $path, $true)
    } catch {
        # A disposable cache must not prevent user execution or print into its
        # raw output. If compilation already succeeded, keep that loaded host.
    } finally {
        if ($null -ne $lock) { $lock.Dispose() }
        foreach ($temporary in $compiled, $staged) {
            if ($null -ne $temporary) { try { [IO.File]::Delete($temporary) } catch {} }
        }
        $hash.Dispose()
    }
    if (-not $loaded) {
        . $compile
        Add-Type -TypeDefinition $source -ReferencedAssemblies $cmdlets -ErrorAction Stop
    }
}
"""


def host_statement(cache_dir_literal: str, source_path_literal: str) -> str:
    """Return the host loader for an already quoted, absolute cache directory and source file."""
    return (
        _LOAD_HOST.replace("{cmdlet_references}", _CMDLET_REFERENCES)
        .replace("{cache_dir}", cache_dir_literal)
        .replace("{source_path}", source_path_literal)
        .replace("{source_hash}", f"'{_source_hash(HOST_SOURCE_PATH)}'")
    )


@functools.cache
def _source_hash(path: Path) -> str:
    """The source's SHA-256 as the loader computes it from the text it reads (Base64)."""
    # Undecoded line ends, as .NET's ReadAllText keeps them.
    text = path.read_bytes().decode("utf-8-sig", errors="replace")
    return base64.b64encode(hashlib.sha256(text.encode("utf-8")).digest()).decode("ascii")


def in_memory_host_statement() -> str:
    """Compile the same cmdlet guards inside one remote PowerShell process."""
    source = base64.b64encode(HOST_SOURCE_PATH.read_bytes()).decode("ascii")
    return (
        "& { $ErrorActionPreference = 'Stop'\n"
        + "if ($PSVersionTable.PSVersion.Major -lt 6) {\n"
        + "$cmdlets = @([psobject].Assembly.Location, 'System.Core', 'System', "
        + "(Get-Command Microsoft.PowerShell.Management\\Get-Location)"
        + ".ImplementingType.Assembly.Location, "
        + "(Get-Command Microsoft.PowerShell.Utility\\Out-File)"
        + ".ImplementingType.Assembly.Location)\n"
        + "} else {\n"
        + _CMDLET_REFERENCES
        + "\n}"
        + "\n$source = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('"
        + source
        + "'))\nAdd-Type -TypeDefinition $source -ReferencedAssemblies $cmdlets "
        + "-ErrorAction Stop }\n"
    )

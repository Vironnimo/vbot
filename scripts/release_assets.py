"""Check that a set of release assets is complete before or after publication.

A complete release carries, for every platform and shape vBot ships, the signed
update package, its signature and its runtime inventory; Windows shapes also
carry their installer. ``vbot-release.json`` names the published version and
whether signed split archives are available. The publishers record installer
and other legacy asset digests in the identity with ``--record-digests``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli.application.package_parts import SPLIT_PACKAGE_PROTOCOL, part_name

WINDOWS_SHAPES = ("server", "server-desktop", "desktop-client")
LINUX_PLATFORMS = ("linux-aarch64", "linux-x86_64")
PACKAGE_STEMS = tuple(f"vbot-windows-x86_64-{shape}" for shape in WINDOWS_SHAPES) + tuple(
    f"vbot-{platform}-server" for platform in LINUX_PLATFORMS
)
SPLIT_ARCHIVES = {
    part_name(f"{stem}.zip", part) for stem in PACKAGE_STEMS for part in ("app", "runtime")
}
SPLIT_ASSETS = SPLIT_ARCHIVES | {f"{archive}.sig" for archive in SPLIT_ARCHIVES}
IDENTITY = "vbot-release.json"
#: Installed updaters refuse a larger identity (``cli/application/packages.py``
#: ``MAX_IDENTITY_BYTES``), so the published one, digests included, stays within it.
IDENTITY_LIMIT = 4096


def expected_assets(
    version: str, channel: str | None = "release", *, split_packages: bool = False
) -> set[str]:
    names = {IDENTITY}
    if channel == "release":
        names.add("vbot-changelog.json")
    for stem in PACKAGE_STEMS:
        names |= {f"{stem}.zip", f"{stem}.zip.sig", f"{stem}-runtime-inventory.json"}
    names |= {f"vBot-{version}-windows-x86_64-{shape}.exe" for shape in WINDOWS_SHAPES}
    if split_packages:
        names |= SPLIT_ASSETS
    return names


def problems(
    names: Iterable[str],
    version: str,
    *,
    identity: dict[str, object] | None = None,
    revision: str | None = None,
    channel: str | None = "release",
    require_split: bool = False,
) -> list[str]:
    found = set(names)
    protocol = identity.get("split_package_protocol") if identity is not None else None
    split_packages = type(protocol) is int and protocol == SPLIT_PACKAGE_PROTOCOL
    expected = expected_assets(version, channel, split_packages=split_packages or require_split)
    result = [f"missing asset {name}" for name in sorted(expected - found)]
    if not split_packages and (require_split or found & SPLIT_ASSETS):
        result.append(f"{IDENTITY} must declare split_package_protocol {SPLIT_PACKAGE_PROTOCOL}")
    if identity is not None:
        wanted = {"version": version, "revision": revision, "channel": channel}
        for key, value in wanted.items():
            if value is not None and identity.get(key) != value:
                result.append(f"{IDENTITY} names {key} {identity.get(key)!r}, expected {value!r}")
    return result


def record_digests(directory: Path) -> str | None:
    """Record asset digests within the byte limit existing updaters accept.

    Split archives and their signature files use detached signature verification.
    """
    path = directory / IDENTITY
    identity = json.loads(path.read_text(encoding="utf-8"))
    excluded = {IDENTITY}
    if identity.get("split_package_protocol") == SPLIT_PACKAGE_PROTOCOL:
        excluded |= SPLIT_ASSETS
    digests: dict[str, str] = {}
    for item in sorted(directory.iterdir()):
        if item.is_file() and item.name not in excluded:
            with item.open("rb") as handle:
                digests[item.name] = hashlib.file_digest(handle, "sha256").hexdigest()
    identity["assets"] = digests
    content = (json.dumps(identity, separators=(",", ":")) + "\n").encode("utf-8")
    if len(content) > IDENTITY_LIMIT:
        return (
            f"{IDENTITY} with the digests of {len(digests)} assets has {len(content)} bytes; "
            f"installed updaters accept at most {IDENTITY_LIMIT}"
        )
    path.write_bytes(content)
    return None


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--dir", type=Path, help="Directory holding the assets to publish")
    source.add_argument("--names", type=Path, help="File listing published asset names")
    parser.add_argument("--identity", type=Path, help="Published release identity for --names")
    parser.add_argument("--version", required=True)
    parser.add_argument("--revision")
    parser.add_argument("--channel", choices=("release", "main"))
    parser.add_argument("--require-split", action="store_true", help="Require signed split assets")
    parser.add_argument(
        "--record-digests",
        action="store_true",
        help=f"Once the check passes, add installer and legacy asset SHA-256 digests to {IDENTITY}",
    )
    args = parser.parse_args(argv)
    if args.record_digests and args.dir is None:
        parser.error("--record-digests needs --dir")
    if args.identity is not None and args.names is None:
        parser.error("--identity needs --names")
    identity = None
    if args.dir is not None:
        names = [path.name for path in args.dir.iterdir() if path.is_file() and path.stat().st_size]
        if (args.dir / IDENTITY).is_file():
            identity = json.loads((args.dir / IDENTITY).read_text(encoding="utf-8"))
    else:
        names = args.names.read_text(encoding="utf-8").split()
        if args.identity is not None:
            content = args.identity.read_bytes()
            if len(content) > IDENTITY_LIMIT:
                print(f"Release assets: {IDENTITY} exceeds {IDENTITY_LIMIT} bytes", file=sys.stderr)
                return 1
            identity = json.loads(content)
    found = problems(
        names,
        args.version,
        identity=identity,
        revision=args.revision,
        channel=args.channel,
        require_split=args.require_split,
    )
    if not found and args.record_digests:
        failure = record_digests(args.dir)
        found = [failure] if failure else []
    for problem in found:
        print(f"Release assets: {problem}", file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())

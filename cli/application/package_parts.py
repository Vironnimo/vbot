"""Names and file partition shared by package builders and installed updaters."""

from typing import Literal

SPLIT_PACKAGE_PROTOCOL = 1
_NATIVE_LAUNCHERS = frozenset(
    {
        "vbot",
        "vbot.exe",
        "vbot.gui.exe",
        "vbot.server.exe",
        "vbot.desktop.exe",
        "vbot.update.exe",
        "vbot.python.exe",
    }
)
_WHEEL_BINARIES = frozenset({"uv", "uvx", "uv.exe", "uvw.exe", "uvx.exe"})


def is_runtime_member(name: str) -> bool:
    """Whether a payload member belongs to the reusable runtime."""
    root, separator, relative = name.casefold().partition("/")
    if root != "runtime" or not separator or relative in _NATIVE_LAUNCHERS:
        return False
    library, _, site_entry = relative.partition("/site-packages/")
    if library == "lib" or library.startswith("lib/python3."):
        # pip embeds the build interpreter path in generated console scripts
        # and records their hashes in RECORD. Ship those with the application.
        package, _, member = site_entry.partition("/")
        if package == "bin":
            # The uv wheel supplies its own large, relocatable binaries here.
            return member in _WHEEL_BINARIES
        if package.endswith(".dist-info") and member == "record":
            return False
    return True


def part_name(full_name: str, part: Literal["app", "runtime"]) -> str:
    """The sibling asset name associated with the existing full archive."""
    return f"{full_name.removesuffix('.zip')}-{part}.zip"

"""Source-readable application payload collection for the package builders."""

from __future__ import annotations

import shutil
from pathlib import Path

from core.utils.file_status import is_file_strict
from vbot_extension_sdk import SDK_VERSION

SHAPES = ("server", "server-desktop", "desktop-client")
APP_COMMON = ("changelog", "core", "cli", "vbot_extension_sdk")
APP_SERVER = ("server", "resources", "webui/dist")
APP_DESKTOP = ("desktop",)
# The Desktop Client hosts the native desktop target without loading the
# Extension or its server-side Tool services. Keep the same source modules in
# both installation shapes; the containing directories are namespace packages.
APP_DESKTOP_TARGET = tuple(
    f"resources/extensions/computer_use/{name}.py"
    for name in (
        "__init__",
        "desktop",
        "target",
        "windows_target",
        "hotkey",
        "_capture",
        "_quick_capture",
        "_imaging",
        "_uia_worker",
        "_win32",
        "_win_accessibility",
        "_win_input",
        "_win_apps",
        "_win_overlay",
        "_color_filter",
        "_remote_wire",
    )
)
APP_DESKTOP_TARGET += (
    "resources/extensions/computer_use/extension.json",
    "resources/extensions/terminal/extension.json",
    "resources/extensions/terminal/desktop.py",
    "resources/extensions/terminal/docs/usage.md",
    "resources/extensions/wakeword/extension.json",
    "resources/extensions/wakeword/desktop.py",
    "resources/extensions/wakeword/docs/usage.md",
    f"resources/sdk/vbot_extension_sdk-{SDK_VERSION}-py3-none-any.whl",
)
APP_FILES = ("pyproject.toml", "LICENSE", "THIRD_PARTY_NOTICES.md")
IGNORED_NAMES = {"__pycache__", ".git", ".mypy_cache", ".pytest_cache", ".ruff_cache"}


class PayloadError(RuntimeError):
    """Application source cannot form a safe, complete payload."""


def app_paths(shape: str) -> tuple[str, ...]:
    """Return source-relative application paths for an installation shape."""
    if shape not in SHAPES:
        raise PayloadError(f"unsupported install shape: {shape}")
    paths = list(APP_COMMON)
    if shape == "server":
        paths.append("desktop/icon.ico")
    if shape != "desktop-client":
        paths.extend(APP_SERVER)
    if shape != "server":
        paths.extend(APP_DESKTOP)
    if shape == "desktop-client":
        paths.extend(APP_DESKTOP_TARGET)
    paths.extend(APP_FILES)
    return tuple(paths)


def _reject_link(path: Path, source: Path) -> None:
    if path.is_symlink() or path.is_junction():
        raise PayloadError(f"source payload contains a link: {path.relative_to(source)}")


def _copy_tree(source: Path, destination: Path, payload_root: Path) -> None:
    _reject_link(source, payload_root)
    destination.mkdir(parents=True, exist_ok=True)
    for child in sorted(source.iterdir(), key=lambda item: item.name.casefold()):
        _reject_link(child, payload_root)
        if child.name in IGNORED_NAMES or child.suffix in {".pyc", ".pyo"}:
            continue
        target = destination / child.name
        if child.relative_to(payload_root).parts == ("resources", "native"):
            continue
        if child.is_dir():
            _copy_tree(child, target, payload_root)
        elif child.is_file():
            shutil.copy2(child, target)


def _share_bundled_page_fonts(app_root: Path) -> None:
    """Keep the bundled pages' relative URLs and store byte-identical fonts once."""
    shared_assets = app_root / "webui/dist/assets"
    for assets in sorted(app_root.glob("resources/extensions/*/web/assets")):
        aliases = assets.parent / ".vbot-shared-fonts"
        for font in sorted(assets.glob("geist-*.woff2", case_sensitive=True)):
            shared = shared_assets / font.name
            if (
                is_file_strict(font)
                and is_file_strict(shared)
                and font.read_bytes() == shared.read_bytes()
            ):
                # FileDelivery recognizes this marker only in the bundled page.
                aliases.mkdir(exist_ok=True)
                (aliases / (font.name + ".ref")).touch(exist_ok=False)
                font.unlink()


_NATIVE_TARGETS = {
    "windows-x86_64": ("x86_64-pc-windows-msvc", "x86_64-windows"),
    "linux-aarch64": ("aarch64-unknown-linux-gnu", "aarch64-linux"),
    "linux-x86_64": ("x86_64-unknown-linux-musl", "x86_64-linux"),
}


def copy_application(source: Path, destination: Path, shape: str, *, platform: str) -> None:
    """Copy the safe runtime source surface and provision platform-specific native files."""
    source = source.resolve()
    for relative in app_paths(shape):
        item = source / relative
        if not item.exists():
            raise PayloadError(f"required application payload is missing: {relative}")
        _reject_link(item, source)
        target = destination / relative
        if item.is_dir():
            _copy_tree(item, target, source)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)
    if shape != "desktop-client":
        _share_bundled_page_fonts(destination)
        # Both provisioners also run without installed application dependencies.
        from cli.himalaya_runtime import provision_himalaya_runtime
        from cli.search_runtime import provision_search_runtime

        search_target, himalaya_target = _NATIVE_TARGETS[platform]
        source_resources, app_resources = source / "resources", destination / "resources"
        provision_search_runtime(app_resources, target=search_target, reuse_from=source_resources)
        provision_himalaya_runtime(
            app_resources, target=himalaya_target, reuse_from=source_resources
        )

"""Explicit installation of the pinned, optional WhatsApp Node bridge."""

from __future__ import annotations

import asyncio
import hashlib
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

from core.channels.config import ChannelError
from core.utils.file_status import is_link_status, stat_or_none
from core.utils.ids import new_id
from core.utils.workers import OwnerWorkerPools

BRIDGE_WORKERS = OwnerWorkerPools[Path](name="channel-whatsapp-bridge", max_workers=1)
BRIDGE_SOURCE = Path(__file__).with_name("whatsapp_bridge")
BRIDGE_FILES = ("package.json", "package-lock.json", "bridge.js", "gate.js", "delivery.js")


def bridge_directory(state_dir: Path) -> Path:
    return state_dir / "bridge"


def node_executable() -> str:
    node = shutil.which("node")
    if node is None:
        raise ChannelError(
            "WhatsApp needs Node.js 22 or newer on the vBot server. "
            "Install Node.js, then retry setup."
        )
    return node


def bridge_digest() -> str:
    digest = hashlib.sha256()
    for name in BRIDGE_FILES:
        digest.update((BRIDGE_SOURCE / name).read_bytes())
    return digest.hexdigest()


def bridge_ready(state_dir: Path) -> bool:
    target = bridge_directory(state_dir)
    try:
        with (target / ".ready").open("rb") as marker:
            expected = bridge_digest().encode("ascii")
            if marker.read(len(expected) + 1) != expected:
                return False
        return (target / "node_modules/@whiskeysockets/baileys/package.json").is_file()
    except OSError:
        return False


def child_options() -> dict[str, Any]:
    if sys.platform == "win32":
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


def reset_pairing(state_dir: Path) -> None:
    root = state_dir / "whatsapp"
    auth = root / "auth"
    try:
        for directory in (root, auth):
            status = stat_or_none(directory, follow_symlinks=False)
            if status is None:
                return
            if is_link_status(status) or not stat.S_ISDIR(status.st_mode):
                raise ChannelError("Invalid WhatsApp credential directory")
        auth.rename(root / new_id("revoked"))
    except OSError as error:
        raise ChannelError("Invalid WhatsApp credential directory") from error


def _setup_executables() -> tuple[str, Path]:
    node = node_executable()
    npm = shutil.which("npm")
    npm_cli = Path(npm).resolve().parent / "node_modules/npm/bin/npm-cli.js" if npm else Path()
    # On Unix npm is commonly a symlink directly to npm-cli.js.
    if npm and not npm_cli.is_file() and Path(npm).resolve().name == "npm-cli.js":
        npm_cli = Path(npm).resolve()
    if not npm_cli.is_file():
        raise ChannelError("WhatsApp setup needs npm alongside Node.js on the server")
    return node, npm_cli


async def install_bridge(state_dir: Path) -> None:
    worker = BRIDGE_WORKERS.for_owner(state_dir)
    node, npm_cli = await worker.run(_setup_executables)
    process = await asyncio.create_subprocess_exec(
        node,
        "--version",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        **child_options(),
    )
    try:
        async with asyncio.timeout(15):
            version, _ = await process.communicate()
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode or int(version.decode().strip().lstrip("v").split(".")[0]) < 22:
        raise ChannelError("WhatsApp needs Node.js 22 or newer")
    target = bridge_directory(state_dir)

    def prepare() -> None:
        target.mkdir(parents=True, exist_ok=True)
        (target / ".ready").unlink(missing_ok=True)
        for name in BRIDGE_FILES:
            shutil.copyfile(BRIDGE_SOURCE / name, target / name)

    await worker.run(prepare)
    process = await asyncio.create_subprocess_exec(
        node,
        str(npm_cli),
        "ci",
        "--ignore-scripts",
        "--no-audit",
        "--no-fund",
        cwd=target,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
        **child_options(),
    )
    try:
        async with asyncio.timeout(300):
            code = await process.wait()
        if code:
            raise ChannelError(
                "WhatsApp dependency installation failed. "
                "Check server network access and retry setup."
            )
        # Verify the exact imports before publishing readiness.
        verify = await asyncio.create_subprocess_exec(
            node,
            "--input-type=module",
            "-e",
            "import '@whiskeysockets/baileys'; import 'qrcode'; import 'pino';",
            cwd=target,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            **child_options(),
        )
        try:
            async with asyncio.timeout(30):
                if await verify.wait():
                    raise ChannelError("WhatsApp dependency verification failed")
        finally:
            if verify.returncode is None:
                verify.kill()
                await verify.wait()

        def mark_ready() -> None:
            (target / ".ready").write_text(bridge_digest())

        await worker.run(mark_ready)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()

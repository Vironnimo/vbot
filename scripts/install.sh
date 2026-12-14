#!/usr/bin/env bash
# vBot installer for Linux (Raspberry Pi OS 64-bit and other ARM64 or x86-64 systems).
#
# Downloads the signed vBot server package for this machine, installs it as a
# per-user application, links the `vbot` command into ~/.local/bin and runs the
# server as the systemd user unit vbot.service. The package brings its own
# Python; the machine needs only curl and python3.
#   curl --proto '=https' -fsSL https://raw.githubusercontent.com/Vironnimo/vbot/main/scripts/install.sh | bash
# Safer: download it, read it, then run it.
set -euo pipefail

# Release downloads, unlike the GitHub API, have no anonymous request limit.
DOWNLOADS="https://github.com/Vironnimo/vbot/releases"
IDENTITY="vbot-release.json"
# Updates verify every package against this key.
RELEASE_PUBLIC_KEY="8gLB0IOKj1jlmhDxtNq3tRS1HgYwIv+tntzyVMiUiuQ="

INSTALL_DIR="${VBOT_DIR:-${HOME}/.local/share/vbot}"
DATA_DIR="${HOME}/.vbot"
HOST=""
PORT="22332"
# Who may connect to the server; passed on only when given.
ACCESS_ARGS=()
CHANNEL="release"
VERSION=""
NO_AUTOSTART=0
SETUP="auto"
BIN_DIR="${HOME}/.local/bin"

usage() {
    cat <<USAGE
Usage: install.sh [options]

Options:
  --dir <path>        Application directory (default: ~/.local/share/vbot or \$VBOT_DIR)
  --main              Install the newest main build; updates then follow main
  --version <version> Install a specific release (for example 0.2.0 or v0.2.0)
  --data-dir <path>   Server data directory (default: ~/.vbot)
  --host <host>       Server bind host (default: 127.0.0.1, or 0.0.0.0 for --access lan)
  --port <port>       Server port (default: 22332)
  --access <mode>     Who may connect: local (this computer only, default), lan (home
                      network without login) or authenticated (with login, internet)
  --allow-network <cidr>   lan: also admit this network, such as a VPN's (repeatable)
  --allow-host <name>      also accept this name in a request's Host header (repeatable)
  --public-url <url>       authenticated: the https:// address browsers use
  --trusted-proxy <ip>     authenticated: the reverse proxy that terminates HTTPS (repeatable)
  --tls-cert <path>        authenticated: certificate chain file for direct HTTPS
  --tls-key <path>         authenticated: private key file for direct HTTPS
  --no-autostart      Do not register the systemd user unit or start the server
  --setup <mode>      auto (default), terminal, browser, or later. Auto continues
                      in this terminal when interactive and the server is started
  -h, --help          Show this help
USAGE
}

status_line() {
    local state="$1" message="$2" color="36"
    case "$state" in
        OK) color="32" ;;
        WARN) color="33" ;;
        ERROR) color="31" ;;
    esac
    if [ -t 1 ] && [ "${TERM:-}" != "dumb" ] && [ -z "${NO_COLOR:-}" ]; then
        printf '\033[%sm%s\033[0m %s\n' "$color" "$state" "$message"
    else
        printf '%s %s\n' "$state" "$message"
    fi
}

fail() {
    status_line ERROR "$1" >&2
    exit 1
}

require_value() {
    [ "$#" -ge 2 ] && [ -n "$2" ] || fail "$1 needs a value"
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --dir) require_value "$@"; INSTALL_DIR="$2"; shift 2 ;;
        --main) CHANNEL="main"; shift ;;
        --version) require_value "$@"; VERSION="$2"; shift 2 ;;
        --data-dir) require_value "$@"; DATA_DIR="$2"; shift 2 ;;
        --host) require_value "$@"; HOST="$2"; shift 2 ;;
        --port) require_value "$@"; PORT="$2"; shift 2 ;;
        --access | --allow-network | --allow-host | --public-url | --trusted-proxy | --tls-cert | --tls-key)
            require_value "$@"; ACCESS_ARGS+=("$1" "$2"); shift 2 ;;
        --no-autostart) NO_AUTOSTART=1; shift ;;
        --setup) require_value "$@"; SETUP="$2"; shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; fail "Unknown option: $1" ;;
    esac
done

case "$SETUP" in
    auto | terminal | browser | later) ;;
    *) fail "--setup needs auto, terminal, browser, or later" ;;
esac
TERMINAL_AVAILABLE=0
SETUP_ARGS=(setup)
if [ -t 1 ] && { [ -t 0 ] || ( : </dev/tty ) 2>/dev/null; }; then
    TERMINAL_AVAILABLE=1
fi
if [ "$SETUP" = "auto" ]; then
    SETUP_ARGS+=(--if-needed)
    if [ "$TERMINAL_AVAILABLE" -eq 1 ] && [ "$NO_AUTOSTART" -eq 0 ]; then
        SETUP="terminal"
    else
        SETUP="later"
    fi
fi
if [ "$SETUP" = "terminal" ] && [ "$TERMINAL_AVAILABLE" -eq 0 ]; then
    fail "--setup terminal needs an interactive terminal; use --setup browser or --setup later"
fi

[ "$CHANNEL" = "main" ] && [ -n "$VERSION" ] && fail "Choose either --main or --version"
if [ -n "$VERSION" ]; then
    VERSION="${VERSION#v}"
    [[ "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] \
        || fail "--version needs a release version such as 0.2.0 or v0.2.0"
fi
case "$PORT" in
    "" | *[!0-9]*) fail "--port must be a number" ;;
esac
[ "$(uname -s)" = "Linux" ] || fail "This installer is for Linux; use install.ps1 on Windows"
case "$(uname -m)" in
    aarch64 | arm64) PLATFORM="linux-aarch64" ;;
    x86_64 | amd64) PLATFORM="linux-x86_64" ;;
    *) fail "vBot packages exist for 64-bit ARM and x86-64 Linux, not $(uname -m). On a Raspberry Pi, install the 64-bit Raspberry Pi OS." ;;
esac
command -v curl >/dev/null || fail "curl is missing; install it first (sudo apt install curl)"
command -v python3 >/dev/null || fail "python3 is missing; install it first (sudo apt install python3)"

INSTALL_DIR="$(python3 -c 'import os, sys; print(os.path.abspath(os.path.expanduser(sys.argv[1])))' "$INSTALL_DIR")"
DATA_DIR="$(python3 -c 'import os, sys; print(os.path.abspath(os.path.expanduser(sys.argv[1])))' "$DATA_DIR")"
PENDING="$INSTALL_DIR/.install-pending"
if [ -f "$INSTALL_DIR/application.json" ] && [ ! -e "$PENDING" ] && [ ! -L "$PENDING" ]; then
    ACTIVE_VERSION=$(head -n 1 "$INSTALL_DIR/active-version" 2>/dev/null | tr -d '\r') || ACTIVE_VERSION=""
    case "$ACTIVE_VERSION" in
        "" | *[!A-Za-z0-9_.-]* | .*)
            fail "The vBot installation at $INSTALL_DIR is incomplete. Its active-version file is missing or invalid."
            ;;
    esac
    ACTIVE_RUNTIME="$INSTALL_DIR/versions/$ACTIVE_VERSION/runtime/bin/python3"
    if [ ! -f "$INSTALL_DIR/vbot" ] || [ ! -x "$INSTALL_DIR/vbot" ] \
        || [ ! -f "$ACTIVE_RUNTIME" ] || [ ! -x "$ACTIVE_RUNTIME" ]; then
        fail "The vBot installation at $INSTALL_DIR is incomplete. Its launcher or active runtime is missing or cannot be executed."
    fi
    status_line OK "vBot is already installed at $INSTALL_DIR"
    echo "Update it with: $INSTALL_DIR/vbot update"
    exit 0
fi

if [ "$CHANNEL" = "main" ]; then
    BASE="$DOWNLOADS/download/main-build"
    RELEASE="the newest main build"
elif [ -n "$VERSION" ]; then
    BASE="$DOWNLOADS/download/v$VERSION"
    RELEASE="release v$VERSION"
else
    BASE="$DOWNLOADS/latest/download"
    RELEASE="the latest release"
fi
ASSET="vbot-${PLATFORM}-server.zip"

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

status_line WORK "Looking up $RELEASE"
curl --proto '=https' -fsSL "$BASE/$IDENTITY" -o "$WORK/$IDENTITY" \
    || fail "Could not read $IDENTITY of $RELEASE from $BASE: the release does not exist, publishes no $IDENTITY, or GitHub cannot be reached"
# The release identity names the version and records the SHA256 digest of each
# asset; both the version and the package's digest are required.
FACTS="$(python3 - "$WORK/$IDENTITY" "$ASSET" "$CHANNEL" "$VERSION" <<'PY'
import json, re, sys
try:
    with open(sys.argv[1], encoding="utf-8") as handle:
        identity = json.load(handle)
except (OSError, ValueError):
    raise SystemExit(1)
if not isinstance(identity, dict) or identity.get("schema_version") != 1:
    raise SystemExit(1)
version = identity.get("version")
if identity.get("channel") != sys.argv[3]:
    raise SystemExit(1)
if sys.argv[4] and version != sys.argv[4]:
    raise SystemExit(1)
assets = identity.get("assets")
digest = assets.get(sys.argv[2]) if isinstance(assets, dict) else None
if not isinstance(version, str) or not re.fullmatch(r"[0-9A-Za-z.+-]{1,64}", version):
    raise SystemExit(1)
if not (isinstance(digest, str) and re.fullmatch(r"[0-9a-fA-F]{64}", digest)):
    raise SystemExit(1)
print(version, digest.lower())
PY
)" || fail "$BASE/$IDENTITY is not a valid vBot release identity"
read -r RELEASE_VERSION ASSET_SHA256 <<<"$FACTS"
ASSET_BASE="$BASE"
if [ "$CHANNEL" = "release" ] && [ -z "$VERSION" ]; then
    # Pin the tag the latest identity names: releases/latest can move to a newer
    # release before the download, which would mix two releases.
    [[ "$RELEASE_VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] \
        || fail "$BASE/$IDENTITY names no valid release version"
    ASSET_BASE="$DOWNLOADS/download/v$RELEASE_VERSION"
fi

status_line WORK "Downloading $ASSET of vBot $RELEASE_VERSION"
curl --proto '=https' -fL --progress-bar "$ASSET_BASE/$ASSET" -o "$WORK/$ASSET" \
    || fail "Could not download $ASSET_BASE/$ASSET: the release publishes no package for $PLATFORM, or GitHub cannot be reached"
ACTUAL="$(python3 -c 'import hashlib, sys; print(hashlib.file_digest(open(sys.argv[1], "rb"), "sha256").hexdigest())' "$WORK/$ASSET" 2>/dev/null \
    || sha256sum "$WORK/$ASSET" | cut -d " " -f 1)"
[ "$ACTUAL" = "$ASSET_SHA256" ] \
    || fail "The downloaded package does not match the SHA256 digest in $IDENTITY. A newer build may have replaced the release files meanwhile (main builds are replaced in place); run the installer again"

status_line WORK "Unpacking the package"
python3 - "$WORK/$ASSET" "$WORK/payload" <<'PY'
import os, sys, zipfile
with zipfile.ZipFile(sys.argv[1]) as bundle:
    for item in bundle.infolist():
        target = bundle.extract(item, sys.argv[2])
        if (item.external_attr >> 16) & 0o111:
            os.chmod(target, 0o755)
PY

status_line WORK "Installing vBot into $INSTALL_DIR"
RECOVERY_PROTOCOL="$(python3 - "$WORK/payload/release.json" <<'PY'
import json, sys
with open(sys.argv[1], encoding="utf-8") as manifest:
    protocol = json.load(manifest).get("first_install_recovery_protocol")
print("1" if type(protocol) is int and protocol == 1 else "0")
PY
)" || fail "Could not read the downloaded package manifest"
if [ "$RECOVERY_PROTOCOL" = "0" ] && { [ -e "$PENDING" ] || [ -L "$PENDING" ]; }; then
    fail "The pending installation requires its original verified package. For another release choose another installation directory"
fi
APPLICATION_INSTALL=("$WORK/payload/runtime/bin/python3" -I -B -X utf8 -m cli.application.install
    --root "$INSTALL_DIR" --payload "$WORK/payload" --shape server \
    ${HOST:+--host "$HOST"} --port "$PORT" --data-dir "$DATA_DIR" \
    --public-key "$RELEASE_PUBLIC_KEY" --channel "$CHANNEL" \
    ${ACCESS_ARGS[@]+"${ACCESS_ARGS[@]}"})
if [ "$RECOVERY_PROTOCOL" = "1" ]; then
    "${APPLICATION_INSTALL[@]}" --defer-completion || fail "The installation could not be prepared"
else
    "${APPLICATION_INSTALL[@]}" || fail "The installation failed"
fi
VBOT="$INSTALL_DIR/vbot"

mkdir -p "$BIN_DIR"
if [ ! -e "$BIN_DIR/vbot" ] || [ -L "$BIN_DIR/vbot" ]; then
    ln -sfn "$VBOT" "$BIN_DIR/vbot"
    status_line OK "Linked the vbot command into $BIN_DIR"
else
    status_line WARN "$BIN_DIR/vbot already exists and was left alone; run $VBOT directly"
fi

if [ "$NO_AUTOSTART" -eq 0 ]; then
    "$VBOT" autostart enable >/dev/null || fail "The systemd user unit could not be registered; inspect: $VBOT autostart enable"
    status_line OK "Registered the systemd user unit vbot.service"
fi

if [ "$RECOVERY_PROTOCOL" = "1" ]; then
    "${APPLICATION_INSTALL[@]}" --finish || fail "The installation could not be completed"
fi
status_line OK "vBot installed at $INSTALL_DIR"

if [ "$NO_AUTOSTART" -eq 0 ]; then
    # Lingering starts the server at boot, before anyone logs in.
    if [ "$(loginctl show-user "$(id -un)" --property=Linger --value 2>/dev/null)" != "yes" ]; then
        if command -v sudo >/dev/null && sudo loginctl enable-linger "$(id -un)"; then
            status_line OK "Enabled login lingering, so vBot starts at boot"
        else
            status_line WARN "Login lingering is off, so vBot starts only once you log in. Enable it with: sudo loginctl enable-linger $(id -un)"
        fi
    fi
    "$VBOT" server start >/dev/null || fail "The server did not start; inspect: $VBOT server status"
    case "$HOST" in
        "" | 0.0.0.0 | "::") LOCAL_HOST="127.0.0.1" ;;
        *) LOCAL_HOST="$HOST" ;;
    esac
    status_line OK "The server is running at http://$LOCAL_HOST:$PORT"
fi

echo
echo "Data: $DATA_DIR"
echo "Commands: vbot server status | vbot application access show | vbot update | vbot uninstall"
case ":$PATH:" in
    *":$BIN_DIR:"*) ;;
    *) echo "Open a new login shell so that $BIN_DIR is on your PATH, or run $VBOT directly." ;;
esac

if [ "$SETUP" != "later" ]; then
    SETUP_READY=1
    if [ "$NO_AUTOSTART" -eq 1 ]; then
        # An explicit setup starts the server once, without registering Autostart.
        "$VBOT" server start || SETUP_READY=0
    fi
    if [ "$SETUP_READY" -eq 1 ]; then
        if [ "$SETUP" = "browser" ]; then
            "$VBOT" "${SETUP_ARGS[@]}" --browser || SETUP_READY=0
        elif [ -t 0 ]; then
            "$VBOT" "${SETUP_ARGS[@]}" || SETUP_READY=0
        else
            # With curl | bash stdin contains this script, not keyboard input.
            "$VBOT" "${SETUP_ARGS[@]}" </dev/tty || SETUP_READY=0
        fi
    fi
    if [ "$SETUP_READY" -eq 0 ]; then
        status_line WARN "vBot is installed. Continue its setup with 'vbot setup' or in the WebUI."
    fi
fi

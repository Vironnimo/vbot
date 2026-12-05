# Linux server package

`scripts/build_linux.py` builds the signed Linux server package
(`vbot-linux-<arch>-server.zip`) for `linux-aarch64` (Raspberry Pi OS 64-bit and other
ARM64 distributions) and `linux-x86_64`. Build each platform on a host of that platform:
the builder runs the runtime it packages to install and check its dependencies.

```bash
python scripts/build_linux.py --source . --output build/linux --platform linux-x86_64 \
  --version "$(python -c "import tomllib; print(tomllib.load(open('pyproject.toml','rb'))['project']['version'])")" \
  --revision "$(git rev-parse HEAD)"
python scripts/linux/smoke.py --package build/linux/linux-x86_64/server
```

The WebUI must be built first (`npm ci --prefix webui && npm run build --prefix webui`).

CI builds and smokes both architectures without the release private key. A fresh
signing job downloads the tested archives, installs the signing dependency and
runs `scripts/sign_packages.py` with Python isolation enabled. The signer never
unpacks or executes a payload and refuses a private key that does not match the
public identity already published in `scripts/install.sh`. Publishers select
only the resulting `vbot-linux` artifact; intermediate `unsigned-linux-*`
artifacts never reach a release.

CI enables `--split-packages` for publication. The full ZIP still serves the
installer and older updaters. The `-app.zip` contains the complete release file
inventory, application files, the `runtime/vbot` bootstrap and build-dependent
pip scripts and records. The `-runtime.zip` contains the remaining runtime
files, including `runtime/bin/python3`. Both split archives carry a detached
signature. The app archive's inventory binds the runtime files and their
executable permissions to its release.

When `scripts/install.sh` finds an existing application record, it checks the
active pointer, the launcher and its runtime before reporting that vBot is
already installed. An incomplete installation is left in place and reported as
an error before downloading a package.

## Files

- `python.lock.json` pins the python-build-standalone CPython of each platform by URL and
  SHA256. The builder removes headers, Tcl/Tk, tests and every link, and keeps one
  interpreter, `runtime/bin/python3`.
- `requirements-server-linux-<arch>.lock` lock the runtime dependencies. All of them install
  from wheels. Regenerate the package locks and fixed test overlays together from the repository
  root with `python scripts/test_dependencies.py refresh` (requires the declared uv version),
  then run `python scripts/test_dependencies.py check`. The helper constrains common packages
  to the Windows server pins and records input fingerprints; bare uv compile commands omit
  those fingerprints and fail CI/push freshness checks.

- `vbot` is the stable bootstrap. The installation keeps a copy at its root, and the
  `vbot` command on the `PATH` links to it. It runs the CLI of the active version, or with
  `--server` that version's server, which is how the systemd user unit `vbot.service`
  starts it.
- `smoke.py` installs a built package into disposable directories and exercises the CLI,
  the server, an app-only update that reuses the installed runtime, and the uninstall.

# Backend dependency locks

## Refresh and validation

Use the uv version pinned in the `application` extra for `python scripts/test_dependencies.py refresh`. It keeps existing versions where possible and rebuilds all five hashed runtime locks and three hashed test overlays. Platform packaging details are in `scripts/windows/requirements.md` and `scripts/linux/README.md`.

- Runtime lock fingerprints include the Python requirement, target platform, base dependencies and applicable extras. The Windows server lock constrains shared packages across the other runtime locks.
- A test overlay also tracks the build requirements and every runtime lock on its platform. It must not replace any package in its server lock. On Windows, packages it shares with either Desktop shape must match those pins too. That constraint does not extend server tests to Desktop behavior.
- `python scripts/test_dependencies.py check` refuses stale inputs or constraints, empty pins, overlay replacements and conflicting shared pins. `tests/scripts/test_package_build.py` checks stale inputs and attempts to replace runtime packages.

## Verification environments

`scripts/test_dependencies.py install --environment <path>` installs the server lock and test overlay together with hashes and binary wheels. The editable install uses locked Hatchling and its explicit `editables` dependency without resolving fresh dependencies or isolating the build. The helper refuses the invoking interpreter's environment.

Native push checks use the private checkout's virtual environment. WSL caches by the server and test locks, the helper and the base interpreter. It rebinds the editable source for each checkout.

## Import cost

Keep `sniffio` as a direct dependency despite the lack of direct vBot imports. `httpcore` probes for it during async backend detection. An absent package makes those repeated import attempts search `sys.path` on the request path.

# Development: push check and CI details

Local and hosted verification for `development.md`. Operational procedures are in `.vorch/workflows/push-workflow.md` and `.vorch/workflows/release-workflow.md`.

## Push scope and logs

`scripts/push.py` uses a detached checkout in `.worktrees/.push-*`. It runs Ruff, mypy for Windows and Linux, the native pytest suite on every core of the local test pool and the WebUI format check, lint, Vitest and build. On Windows it also runs the Linux suite in WSL (`scripts/linux/push_tests.sh`, cache in `~/.cache/vbot-push`). Failed backend tests get one isolated retry for diagnosis. The first failure still blocks the push (`tests/scripts/test_push.py`).

The push checks the commit from `refs/heads/main` even if a tag has the same name. It disables Git's automatic tag following. Only the full `--hotfix` option skips checks. Native and WSL checks clear inherited `PYTEST_ADDOPTS` and `VBOT_TEST_SHARD` so local test filters cannot narrow the push check.

Each check has a readable log in `.git/vbot-push-logs/checks/`. Rotation records closure order under its lock and keeps the last ten finished checks plus all active ones. An OS lease protects each writer and is released even if it crashes.

## CI and publication

`ci.yml` combines static, authorship, backend and WebUI checks. Backend jobs run the full pytest suite on Linux x64 and ARM64 and across Windows x64 shards. `.github/actions/packaged-python` uses the Linux standalone runtime from `scripts/linux/python.lock.json` or Windows CPython with `scripts/windows/sqlite.lock.json`. This keeps the database journal policy aligned with installations independently of the runner's own SQLite.

- A newer `main-build.yml` run cancels the older run's CI and package jobs. A publication already underway finishes. The signed packages publish to the rolling `main-build` prerelease only when checks and packages pass.
- `release.yml` validates the version's changelog before building packages. In parallel with the builds, `scripts/release_gate.py` looks for a completed `main-build` run of the dispatched commit in which every CI job succeeded, explicitly including `ci / verified`. One such run suffices even if its main-channel package jobs failed or were cancelled. If no run has passed and a CI verdict is pending, the gate waits. It fails when every matching run's CI has failed, been cancelled or finished incomplete, or when no run appeared within ten minutes (`tests/scripts/test_release_gate.py`).
- A documentation-only push ignored by `main-build.yml` needs a manual dispatch for that commit before release. The release input `hotfix` skips this gate and the release-only Windows smokes. It does not skip building either platform's package.

## Backend shards

When `VBOT_TEST_SHARD` is set, every test file belongs to one shard based on its checkout-relative path. Workers skip Python files from other shards before import. The shard also applies to explicit files and Node IDs.

## WSL test scope

Before sending the archive, `push.py` requires a readiness signal from a separate systemd user scope with the test limits. A cold WSL boot can miss the user login even when `wsl.exe` exits successfully. The probe gets up to three 45-second attempts with a 25-second wait on Windows between attempts, allowing an idle distribution to stop on its own. No command stops the distribution or changes system settings. Only the probe retries. A failure after handing off the archive always blocks the push.

The WSL suite runs alongside WebUI in four sequential CI-style shards with up to two workers each, releasing retained state between groups. During that overlap, Vitest uses a third of the available logical CPUs for workers to leave capacity for WSL and Vite transforms. `push.py` puts extraction, setup and all test processes in one systemd user scope: memory reclamation above 2.5 GiB, a hard 3 GiB limit including file cache, and no swap. An OOM kills the whole scope and fails the step, rather than retrying an incomplete suite. This needs WSL 2 with systemd and a working user manager; there is no unbounded fallback. The limit belongs to this test run, not the whole WSL VM: Linux, existing cache and other workloads add to the Windows Task Manager total. CI keeps its own concurrency.

## CI provisioning

Worktrees, push checks, CI and package builds provision the pinned ripgrep and Himalaya executables through `cli.search_runtime` and `cli.himalaya_runtime`. Before pytest, CI also provisions the token estimation encodings. Linux x64 installs the PDF Skill's pinned Playwright Chromium headless shell, with an absolute runner-temp `PLAYWRIGHT_BROWSERS_PATH` visible from isolated test homes. Runners with `pwsh` warm the command parser before the parallel suite to keep cold starts and requests within their deadlines. Windows primes `clang-cl` and builds the native host tests' private standard library archive once per job (`VBOT_TEST_NATIVE_STDLIB`). Either cold setup can take the entire test timeout. CI reports isolated diagnostic retries and keeps the original failure blocking publication even when a retry passes.

## Pages publication

`pages.yml` publishes the bundled MCP client metadata unchanged to the project's GitHub Pages site, with only a small index page alongside it (`extensions/mcp.md` -> OAuth sign-in). It runs on `main` when that document or workflow changes, or on manual dispatch; Pages must first be enabled with the GitHub Actions source. Its validation refuses a document whose client identity differs from the deployment URL. The workflow uses only the built-in token with Pages and OIDC permissions, and never publishes the rest of the repository.

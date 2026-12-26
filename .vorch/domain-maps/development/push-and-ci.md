# Development: push check and CI details

Mechanics behind `development.md` -> Push check and CI that only a change to `scripts/push.py`, the WSL run or the workflows needs.

## Push scope and logs

The push checks the commit from `refs/heads/main` even if a tag has the same name. It disables Git's automatic tag following. Only the full `--hotfix` option skips checks. Native and WSL checks clear inherited `PYTEST_ADDOPTS` and `VBOT_TEST_SHARD` so local test filters cannot narrow the push check.

Rotation records closure order under its lock and keeps the last ten finished checks plus all active ones. An OS lease protects each writer and is released even if it crashes.

## Backend shards

When `VBOT_TEST_SHARD` is set, every test file belongs to one shard based on its checkout-relative path. Workers skip Python files from other shards before import. The shard also applies to explicit files and Node IDs.

## WSL test scope

Before sending the archive, `push.py` requires a readiness signal from a separate systemd user scope with the test limits. A cold WSL boot can miss the user login even when `wsl.exe` exits successfully. The probe gets up to three 45-second attempts with a 25-second wait on Windows between attempts, allowing an idle distribution to stop on its own. No command stops the distribution or changes system settings. Only the probe retries. A failure after handing off the archive always blocks the push.

The WSL suite runs alongside WebUI in four sequential CI-style shards with two workers each, releasing retained state between groups. `push.py` puts extraction, setup and all test processes in one systemd user scope: memory reclamation above 2.5 GiB, a hard 3 GiB limit including file cache, and no swap. An OOM kills the whole scope and fails the step, rather than retrying an incomplete suite. This needs WSL 2 with systemd and a working user manager; there is no unbounded fallback. The limit belongs to this test run, not the whole WSL VM: Linux, existing cache and other workloads add to the Windows Task Manager total. CI keeps its own concurrency.

## CI provisioning

Before pytest, CI provisions the pinned ripgrep and Himalaya executables and the token estimation encodings. Linux x64 installs the PDF Skill's pinned Playwright Chromium headless shell, with an absolute runner-temp `PLAYWRIGHT_BROWSERS_PATH` visible from isolated test homes. Runners with `pwsh` warm the command parser before the parallel suite to keep cold starts and requests within their deadlines. Windows primes `clang-cl` because the first native host build takes 20-30 s. GitHub notifies the maintainer of a red run, and the release workflow checks the latest run on `main`. CI reports isolated diagnostic retries and keeps the original failure blocking publication even when a retry passes.

## Pages publication

`pages.yml` publishes the bundled MCP client metadata unchanged to the project's GitHub Pages site, with only a small index page alongside it (`extensions/mcp.md` -> OAuth sign-in). It runs on `main` when that document or workflow changes, or on manual dispatch; Pages must first be enabled with the GitHub Actions source. Its validation refuses a document whose client identity differs from the deployment URL. The workflow uses only the built-in token with Pages and OIDC permissions, and never publishes the rest of the repository.

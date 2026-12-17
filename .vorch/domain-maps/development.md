# Development Tooling

The tooling that checks, tests, pushes and builds vBot itself: the commit hook, the push check, CI, the local test core pool, the supported Python version and the dependency locks.

## Overview

`scripts/commit_check.py` (run by `.githooks/`), `scripts/push.py`, `.github/workflows/` (`ci.yml`, `main-build.yml`, `release.yml`) and `tests/cpu_pool.py` decide what a commit, a push and a release must pass. Everyday use (commands, what to do when the hook blocks) lives in `.vorch/PROJECT.md` -> Development and Testing, how to write tests in `development/testing.md`; the push and release procedures live in `.vorch/workflows/push-workflow.md` and `release-workflow.md`. This map holds what an agent needs before changing that tooling or the dependency locks; the Python version: `development/python-version.md`. Other workflows have other owners: the package builds `windows-package.yml` and `linux-package.yml` and their smokes `cli/application.md` -> Installers and published packages and the post-publication canary `release-smoke.yml` `.vorch/workflows/release-workflow.md`.

Provider probe CLIs and their disposable Eval workers use Runtime-owned startup policies; source-only verification and production-catalog Eval isolation are distinct (`runtime.md` -> Bootstrap).

## Interpreter and SQLite

The development interpreter must run the SQLite the packages bundle, because its SQLite decides the journal mode of every database (`database.md`), so tests and measurements see what installations run. On Windows run `python -m cli.application.runtime_sqlite` from an elevated terminal after installing or upgrading Python. The Windows installer can remove the pinned DLL even on a patch upgrade. On Linux use a Python whose SQLite runs WAL, such as the packages' runtime of `scripts/linux/python.lock.json`. `cli.application.runtime_sqlite.interpreter_problem` names a mismatch, and `scripts/push.py` (its `sqlite` step), `perf_bench.py` and `perf_load.py` refuse to run on one. Worktrees, push checks, CI and packaging provision the locked native programs via `cli.search_runtime` and `cli.himalaya_runtime`.

## Dependencies

`pyproject.toml` groups are `server`, `cli`, `application`, `desktop`, `local-speech`, `local-tts` and `dev`; frontend: `webui/package.json`. Declare a third-party package in the group of the code that imports it even when another dependency already brings it (`anyio` and `httpx2` for the bundled MCP Extension, `starlette` for the server).

A change to the base dependencies or the `server`, `cli`, `application`, `desktop`, or `dev` extras runs `python scripts/test_dependencies.py refresh` with the declared uv version. This preserves existing package pins where possible, regenerates all five hashed runtime locks and the three hashed test-only overlays, and records their dependency-input fingerprints. `check` refuses stale pyproject inputs, stale runtime constraints and conflicting shared pins. Windows/Linux build details: `scripts/windows/requirements.md`, `scripts/linux/README.md`. The `desktop` Voice stack: `desktop/voice.md` -> Dependencies; optional local speech setup: `model_tasks/speech.md`; the local embedding engine's managed environment recipe (`[tool.vbot.local-embeddings.onnx]`, never a base or extra dependency): `model_tasks/embeddings.md` -> Local Engine.

CI and the push check install the complete platform server runtime lock plus its test overlay into a separate virtual environment; they never resolve a fresh `.[dev]` dependency set or mutate the developer interpreter. Windows test packages shared with either Desktop shape use those shapes' pins as constraints too; this does not add Desktop-specific test coverage. The editable build uses locked Hatchling and its explicit `editables` requirement without build isolation. Native push environments live in the private checkout; WSL keys its cached environment by both locks, the helper and the base interpreter.

`sniffio` stays a direct dependency although vBot never imports it: httpcore probes it on every connection and stream, and each failed probe costs an import and `sys.path` scan (~0.4 ms of GIL time).

## Commit hook

What `scripts/commit_check.py` checks: `.vorch/PROJECT.md` -> Commit hook. It re-stages its fixes only for completely staged files and checks partially staged files as they are in the working tree. A mypy error blocks when it is in a staged file or in a file without uncommitted changes; one in unstaged or untracked work is reported without blocking. Beyond that: mypy runs over the configured project plus staged Python files outside it, once per platform (`--platform`, concurrently, each with its own cache); mypy `--python-version 3.13` covers the speech worker (`OLDER_PYTHON_FILES`) when it or `pyproject.toml` is staged, as CI's static job does on every run (`development/python-version.md` -> Older interpreters); `npm run lint` and `format:check` run over every source when the WebUI packages or the lint or format configuration change. `scripts/_webui_packages.py` compares `webui/node_modules` with `package-lock.json`, and a staged `package.json` that the lock does not record blocks until `npm install` in `webui/` updates the lock. Staged domain maps, `.vorch/PROJECT.md` and `.vorch/GLOSSARY.md` go through `scripts/domain_maps.py`: in maps, non-ASCII characters outside code spans and References entries that name no file block; a root map above `ROOT_BUDGET` (16,000 characters), PROJECT.md above `PROJECT_BUDGET` (30,000) or the glossary above `GLOSSARY_BUDGET` (12,000) that the commit makes larger is reported without blocking. Run without arguments, the script prints the corpus report the domain-map audit starts from (`.vorch/workflows/domain-map-audit-workflow.md`).

- A mypy note goes with the error it follows. Standalone `annotation-unchecked` notices are omitted. Only errors attributable to unstaged work can excuse a failed invocation. A nonzero exit without recognized diagnostics blocks both commits and pushes.
- Authorship: `scripts/commit_authorship.py` enforces the authorship rule of `AGENTS.md` -> Git from four hooks: `pre-commit` and `pre-merge-commit` refuse an AI tool author or committer (`identity`), `commit-msg` strips `Co-Authored-By`, `Claude-Session` and "Generated with" lines (`message`), `pre-push` refuses to push commits that carry either (`push`); CI's `authorship` job checks all of HEAD's history (`history`). The tracked `.claude/settings.json` turns off Claude Code's attribution, pins the git identity through `env`, and enables `core.hooksPath` at session start, so Claude Code sessions in this repository, cloud sessions included, follow it without local setup.
- Attribution stripping matches standalone trailers and footers, preserving prose that mentions them. If stripping would empty a non-empty message, the hook refuses the commit and leaves the original file intact.
- The `dev` extra pins Ruff and mypy exactly so the hook and CI agree; upgrade them deliberately, together with the fixes a new version requires.

## Push check

`python scripts/push.py` checks the commit `main` points to in a private checkout (`.worktrees/.push-*`): Ruff, mypy for both platforms, the complete native pytest suite on every core of the pool, and the WebUI's format check, lint, Vitest and build; on Windows also the complete pytest suite on Linux in WSL (`scripts/linux/push_tests.sh`, cache in WSL's `~/.cache/vbot-push`). It pushes exactly that commit to origin's `main`, as a fast-forward, only when every step passed (`--no-push` checks only; `--hotfix` pushes unchecked). Backend tests that fail run once more alone for diagnosis; the first failure still blocks even when the retry passes. Each run has its own readable log in `.git/vbot-push-logs/checks/`. Procedure: `.vorch/workflows/push-workflow.md`.

## CI

`ci.yml` runs the static checks and the complete pytest suite on Linux (x64 and ARM64) and Windows with the one supported Python version (Windows split into shards through `VBOT_TEST_SHARD`) and the WebUI checks. The backend jobs run on the Python the packages bundle (`.github/actions/packaged-python`): on Linux the python-build-standalone runtime of `scripts/linux/python.lock.json`, on Windows the runner's CPython with the SQLite library of `scripts/windows/sqlite.lock.json`. Their SQLite decides the journal mode the databases run in (`database.md`), so the tests run in the mode installations use; the runners' own SQLite is older and would confine them to the rollback journal.

`main-build.yml` calls it on every push to `main` that changes more than development documentation (`.vorch/`, the root guides), alongside the signed main-channel package builds, and publishes them to the `main-build` prerelease only once CI and every package passed; a newer push cancels the CI and package jobs of an older run. Release CI validates the version's changelog before building packages. CI runs once per commit: `release.yml` does not call it but gates on it, as its `ci` job (`scripts/release_gate.py`) waits until a `main-build` run of the dispatched commit completed with every `ci.yml` job successful, while the release packages build. It fails when that CI failed or was cancelled, or when no run starts within ten minutes (a documentation-only push starts none; dispatch `main-build.yml` then). A hotfix (input `hotfix`) skips that gate and the release-only Windows smokes. The gate names `ci.yml`'s jobs in `CI_JOBS`; its test fails when they diverge.

## Test core pool

Locally, every pytest run of every checkout claims its workers' cores from one pool per machine (all logical cores but two, at least the physical ones, `tests/cpu_pool.py`) and waits while they are busy, so parallel sessions queue instead of overloading the machine. `-n auto` means 2 workers there, an explicit `-n N` at most the pool's size. Nested runs skip the pool while the parent holds cores. Shutdown and failed registration release the cores and restore the environment for later runs in the same interpreter. Each run appends a line to `~/.cache/vbot-test-cores/runs.jsonl` (checkout, cores, wait, duration, outcome). A separate file lock serializes rotation and appends across checkouts. CI skips the pool and uses all cores.

## References

Read these only when your task matches - not by default.

- Writing or changing a test (assertions, timing, Event Loop, home, temporary-file, disk-sync and unreadable-file isolation) -> `development/testing.md`
- Changing the supported Python version or a version pin, or using newer syntax or standard-library names in the speech worker or a bundled Skill script -> `development/python-version.md`
- Changing `scripts/push.py`'s WSL run or log rotation, CI's pre-test provisioning, or the GitHub Pages workflow -> `development/push-and-ci.md`
- Changing Worktree tooling, the load suite, the Tool lab replay or the reasoning replay probe -> `development/harness-scripts.md`

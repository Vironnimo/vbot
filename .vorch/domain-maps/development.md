# Development Tooling

## Overview

This domain owns the commit and push checks, CI gates, dependency locks and test infrastructure. Everyday commands and check setup live in `.vorch/PROJECT.md` under Development and Testing. For procedures use `.vorch/workflows/push-workflow.md` and `.vorch/workflows/release-workflow.md`.

- The Windows and Linux package builds and their smokes belong to `cli/application.md` -> Installers and published packages. The release workflow covers the post-publication canary (`release-smoke.yml`).
- Provider probe CLIs and disposable Eval workers use Runtime startup policies. Keep source-only verification separate from production-catalog Eval isolation (`runtime.md` -> Bootstrap).

## Interpreter and SQLite

Match the packaged interpreter's SQLite journal policy for tests and performance measurements (`database/connections.md` -> Journal policy). Windows requires the pinned DLL, Linux a WAL-safe build. Setup after Python installation or upgrade and mismatch checks are in `development/python-version.md` -> Interpreter and SQLite. Worktrees, push checks, CI and packaging provision the locked native programs via `cli.search_runtime` and `cli.himalaya_runtime`.

## Dependencies

- Run `python scripts/test_dependencies.py refresh` with the declared uv version after changing base dependencies, the `server`, `cli`, `application`, `desktop` or `dev` extras, Python requirements or build requirements. Lock inputs and validation are in `development/dependencies.md`.
- CI and push tests install the shipped platform server dependencies plus a test overlay in a separate environment. Keep Ruff and mypy pinned exactly in `dev` so hook and CI agree. Upgrade them together with the fixes their new versions require.
- Desktop Voice dependencies belong to `desktop/voice.md` -> Dependencies. Local speech uses `model_tasks/speech.md`. Keep local embeddings in the managed `[tool.vbot.local-embeddings.onnx]` recipe outside base and extra dependencies (`model_tasks/embeddings.md` -> Local Engine).

## Commit hook

`scripts/commit_check.py` applies the static checks in `.vorch/PROJECT.md` -> Commit hook. Fix and re-stage only fully staged files. Check partially staged files as they stand in the working tree without rewriting them. A mypy error blocks if the file is staged or clean. Report errors confined to other unstaged or untracked work without blocking. Check both Windows and Linux. See `development/commit-hook.md` for check scope and authorship enforcement.

## Push check

`python scripts/push.py` checks a specific commit of `main` in a private checkout. Push only that commit, only as a fast-forward to origin's `main` and only after every check passes. A passing diagnostic retry never clears a failure. `--no-push` runs the checks alone. `--hotfix` pushes without these checks for a hotfix release.

## CI

`.github/workflows/main-build.yml` runs `ci.yml` and signed package builds together on pushes to `main` except when all changes match its documentation exclusions (`.vorch/` and selected root guides). Publication requires both CI and every package to pass. Every CI job must feed the final `verified` job, including all matrix legs. `release.yml` gates a normal release on the dispatched commit's successful CI, even if `main` has moved. Release and hotfix conditions are in `development/push-and-ci.md`.

## Test core pool

Local pytest runs across checkouts share a machine-wide pool in `tests/cpu_pool.py`. A run waits for its requested cores. CI bypasses the pool and uses its own worker settings.

## References

- Changing commit checks, staging, diagnostic filtering, frontend scope, map validation or authorship enforcement -> `development/commit-hook.md`
- Changing Python dependencies, lockfiles, test environments or their caches -> `development/dependencies.md`
- Writing or changing tests, fixtures, isolation, timing, worker counts or core scheduling -> `development/testing.md`
- Setting up SQLite, changing Python versions or pins, or using newer syntax or standard-library names in the speech worker or a bundled Skill script -> `development/python-version.md`
- Changing the push check, logs, WSL, CI provisioning, shards, release gates or Pages -> `development/push-and-ci.md`
- Changing Worktree tooling, the load suite, the Tool lab replay or the reasoning replay probe -> `development/harness-scripts.md`

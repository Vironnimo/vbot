# Commit checks

## Python diagnostics

`scripts/commit_check.py` checks the configured mypy project plus staged Python files outside it. Windows and Linux run concurrently with separate caches. Staging `pyproject.toml` or the speech worker also enables the older-Python mypy check that CI's static job runs every time (`development/python-version.md` -> Older interpreters).

Group each diagnostic note with the error it follows and omit standalone `annotation-unchecked` notices. Only recognized errors entirely attributable to unstaged work can excuse a failed mypy run at commit. A nonzero exit without recognized errors blocks both commit and push. A broken invocation must never look like an unrelated error (`tests/scripts/test_commit_check.py`).

## Frontend scope

Staging WebUI package files or the lint or formatting configuration selects `npm run lint` and `npm run format:check` over every source. This includes bundled Extension pages. Staged source edits alone select the affected files.

`scripts/_webui_packages.py` compares a staged manifest or lock with its counterpart even when formatting and linting are skipped. A mismatch blocks until `npm install` in `webui/` updates the lock.

With Node.js and `webui/node_modules` present, `check_frontend` uses the same module to compare npm's installation record with the lock. A matching record can outlive a removed package, so the hook also checks both the manifest and the declared executable of Prettier and ESLint before running either. Missing npm skips the all-source commands after these checks. For recovery see `.vorch/PROJECT.md` -> Commit hook.

## Map checks

`scripts/domain_maps.py` checks staged maps, PROJECT.md and GLOSSARY.md. The hook blocks non-ASCII prose in maps and References paths that name no file. A root map, PROJECT.md or GLOSSARY.md that grows beyond its budget produces a warning even when it was already over budget (`.vorch/workflows/domain-map-workflow.md` -> Size budget). Run `python scripts/domain_maps.py` for the full corpus and routing report used by `.vorch/workflows/domain-map-audit-workflow.md`.

## Authorship

`scripts/commit_authorship.py` enforces `AGENTS.md` -> Git. The pre-commit and pre-merge-commit hooks reject a tool author or committer before static checks. The commit-msg hook strips standalone attribution trailers and footers while preserving prose that mentions them. If stripping would empty a nonempty message, the hook blocks and leaves the original file intact.

The pre-push hook checks outgoing commits for both identity and attribution. CI's `authorship` job checks all history reachable from HEAD. The tracked `.claude/settings.json` disables Claude Code attribution, sets the Git identity in its environment and enables `core.hooksPath` at session start, including in cloud sessions.

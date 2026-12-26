# Development: Python version

The one supported CPython version, the files that run on older interpreters, and what a version change must move together. Summary: `.vorch/PROJECT.md` -> Python version.

## Supported version and pins

vBot supports exactly one CPython minor version, the one its packages bundle (currently 3.14, `scripts/package_build.PYTHON_VERSION`). Development checkouts, mypy and every CI job use it too; there is no compatibility floor and no matrix across versions. Changing it is one deliberate commit that moves every pin together: `requires-python` and mypy's `python_version` in `pyproject.toml`, `PYTHON_VERSION` (the Windows builder's runtime check and the Linux runtime layout), the python-build-standalone runtime in `scripts/linux/python.lock.json`, all five runtime dependency locks (regenerated with `--python-version` and checked to resolve with `--only-binary :all:`) and their three test overlays (`development/dependencies.md`), every workflow's and `.github/actions/*`'s `python-version`, and the setup documentation. `tests/scripts/test_package_build.py` fails while one of them disagrees.

Windows package builds and their backend CI tests request the latest stable patch of the supported minor version available to `actions/setup-python`. A local Windows deploy bundles the development interpreter, which needs a separate upgrade (Interpreter and SQLite below).

## Interpreter and SQLite

On Windows, run `python -m cli.application.runtime_sqlite` from an elevated terminal after installing or upgrading Python. Even a patch upgrade can replace the pinned DLL. On Linux use a Python whose SQLite supports the kernel's WAL policy, such as the packages' runtime in `scripts/linux/python.lock.json`.

`cli.application.runtime_sqlite.interpreter_problem` explains a mismatch. The `sqlite` step of `scripts/push.py`, `scripts/perf_bench.py` and `scripts/perf_load.py` refuse a mismatched interpreter.

## Older interpreters

The managed local engine environments (STT, TTS, embeddings: `model_tasks/speech.md`, `model_tasks/embeddings.md`) follow it without a pin of their own: each runs on the server's `major.minor` unless its `[tool.vbot.*]` recipe in `pyproject.toml` names `python`, and setup recreates an environment whose Python differs (`python_changed`). Only Chatterbox's recipe names one, 3.13, because its dependency `spacy-pkuseg` publishes no wheels for newer Pythons (the recipe's comment says when to drop it).

Two kinds of vBot files therefore run on other interpreters: `core/model_tasks/speech_worker.py`, which every speech environment runs, Chatterbox's on 3.13 (it imports only the standard library at startup, and vBot's source only for managed STT, which runs on the server's Python), and the bundled Skill scripts (`resources/skills/*/scripts/**/*.py`, including packages such as the pdf Skill's `pdf_tools`), which run on whatever `python` the host's `PATH` provides. Ruff's global `target-version` is `py314`; `[tool.ruff.per-file-target-version]` pins the speech worker to `py313` and the Skill scripts to `py39`, the oldest version each supports, so neither lint nor formatter introduces newer syntax there. Ruff sees only syntax: the commit hook and CI also run mypy `--python-version 3.13` over the speech worker (`scripts/commit_check.OLDER_PYTHON_FILES` and `OLDER_PYTHON_VERSION`), which rejects standard-library names added after 3.13. `tests/scripts/test_commit_check.py` fails while these pins differ from the oldest Python a speech environment runs; once every speech environment runs on the server's Python, drop the pins and the extra mypy check. Nothing checks the Skill scripts' standard-library use; keep it to what 3.9 offers.

## SQLite transaction control

A Python version change also checks that `sqlite3`'s `autocommit` default is still `LEGACY_TRANSACTION_CONTROL`: the database kernel relies on legacy `isolation_level=None` and issues its own `BEGIN IMMEDIATE`; `autocommit=True` is the forward spelling, but there `commit()` no longer ends an explicit `BEGIN` (`database/connections.md` -> Transaction control).

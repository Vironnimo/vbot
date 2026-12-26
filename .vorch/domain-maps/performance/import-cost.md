# Import cost

Python executes a package's `__init__.py` before any submodule, so an eager re-export can make every CLI startup load a whole service just to read an option bound. The CLI's help and parse error boundary lives in `cli.md` -> Interfaces and `tests/cli/test_startup.py`.

## Package exports

For large packages use a module `__getattr__` and an `_EXPORT_MODULES` mapping as in `core/performance/__init__.py`. Point lightweight exports directly to the defining leaf. Keep choices and bounds needed by Accessors in import-free leaves such as `core/channels/_choices.py` and `core/performance/_limits.py`.

## First use

Move a heavy dependency to the first operation that needs it. If that operation is async, perform the import on the appropriate worker. Avoid paying these costs on server import or unconditional Runtime startup.

- Public fetch loads curl_cffi on a Tool worker before the first request (`tools/web_fetch.md`). The Passage index loads sqlite-vec, which imports numpy, with its first connection or vector (`recall/passage-index.md` -> Index storage). The MCP Extension loads the SDK on a worker when needed for a connection (`extensions/mcp.md`).
- Log watching imports watchfiles on a log worker. Image reading registers the HEIF codec only for a detected HEIC or HEIF container (`core/attachments/images.py`). Tokenizer prewarming imports tiktoken on its background thread (`core/utils/tokens.py`).
- Schema registration in `core/utils/json_schema.py` recognizes a closed subset of valid Draft 2020-12 shapes without importing the validator. Any other shape must go through the standard meta-schema check so registration still reports the same failures. Instance validators load on first use.

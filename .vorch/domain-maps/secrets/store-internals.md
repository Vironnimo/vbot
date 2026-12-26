# Secret Store internals

Read when changing the Secret Store's encryption, key protection and lookup, read states, caching, `reset()` or inter-process locking. The document sections, interfaces and value rules are in `../secrets.md`.

## Store document and status

`SECRET_STORE_FORMAT` in `core/secrets/_document.py` declares sorted keys. `write_json_document` preserves unknown fields and enforces owner-only publication (0o600 on POSIX). `store_id` is a random 128-bit identifier encoded in hex. The key record names the key and its protection (`dpapi` or `key_file`). Its sealed `check` constant proves key ownership. Only DPAPI embeds a wrapped data key. `plaintext_import` exists only during an unfinished conversion (`secrets/plaintext-conversion.md`).

`status()` distinguishes the location found, the locations this process searches (`key_locations`) and the default for a new key (`new_key_location`). `validate_secret_store_file` also checks key availability and damaged entries for `doctor config`.

## Encryption

A sealed entry is `base64(nonce || ciphertext || tag)`, AES-256-GCM with a fresh 96-bit nonce per write; the associated data is `vbot-secret-store/1`, store id, key id, section and name, so a ciphertext copied to another name, section, store or key does not open (`_crypto.py`). Entry names match `ENTRY_NAME_PATTERN`. Values are UTF-8 strings.

## Keys

`default_key_protections()` lists what this system can open; the first one protects a new store (`_keys.py`):

- Windows: `dpapi` first, then `key_file`. DPAPI wraps the key for the current user with entropy bound to store id and key id, never prompting (`CRYPTPROTECT_UI_FORBIDDEN`); the wrapped key lives in `secrets.json`, so a copy of the data directory opens only under the same Windows account on the same computer. Its location reads `Windows DPAPI of the user <DOMAIN\user>, wrapped in secrets.json`, so two processes under different accounts report different locations. `key_file` stays available to open a store created elsewhere with a key file.
- Other systems: `key_file`. By default new keys go in `~/.config/vbot/keys/<store id>.key` so the update shell and later service find the same key. Lookup then searches absolute `$XDG_CONFIG_HOME/vbot/keys/` for legacy keys. Without a resolvable home, legacy lookup still works but creation refuses. `VBOT_SECRET_KEY_FILE` is exclusive and independent of the default directory: adopt the named vBot key-file JSON (`{format_version: 1, key_id, key}`) or create a key there. Key files are 0o600 in a 0o700 directory. `KeyFileProtection.key_paths()` protects these locations from Agent reads.
- A key file is never overwritten: it is written owner-only into a staging file and published with a hard link (exclusive create where links are unsupported), so a key path that already exists fails the creation (an explicit `VBOT_SECRET_KEY_FILE` created meanwhile is adopted), and a missing, foreign or unreadable key makes the store unavailable.

Key-file-backed stores re-read the document and the external key on each access, including writes. When both have identical contents, the store reuses its validated document and decrypted entries. Removing or replacing the key makes the store unavailable immediately, and restoring the original key restores access without restarting. Document-backed protections can cache a view until `secrets.json` changes (Runtime still snapshots credentials at start).

## States

- `absent`: no document. Reads are empty; the first write creates the store and its key. A write never creates a missing data directory, and the data-directory check runs before a key is created.
- `available`: the key opens the key check. A wrong JSON type for an individual sealed value also counts as damaged. Damaged entries are left out of bulk reads (`entry` raises), listed in `status().damaged` and logged once without Provider Account suffixes.
- `unavailable`: the document envelope fails to load or validate, the encryption library or key protection is unavailable, or the key is missing or wrong. Default bulk reads are empty. `entry`, `entries(require_available=True)` and ordinary writes raise `SecretStoreUnavailableError`, and the files stay byte-identical. One WARN names the reason and `vbot data-store secrets reset --yes`; the server keeps starting, credentials report as not configured, `doctor` reports an error on `$.key`, and the data-store status degrades.
- A read that fails with an I/O error (a scanner or backup tool holding `secrets.json`, a key file that cannot be read now) is retried after 50 ms and 200 ms; when it keeps failing, the store reads as unavailable for that access only (`_View.transient`, never cached), logs its own WARN, and the next access tries again. Format and validation failures can be cached until the document changes (key files: Keys). Loading a new document version also repairs inherited file permissions from earlier releases.
- `reset()` refuses a store this process opens and a transient failure. A missing-file error while opening a document or key whose directory entry exists counts as a transient read failure. It saves a private copy at `<data-dir>/quarantine/secret-store/<UTC stamp>-<hex>/secrets.json` before it atomically replaces the original with an empty store. The copy opens again with its key (for example with `SecretStore(<that folder>)`).

## Locking

`<data-dir>/secrets.lock` is the inter-process write lock; it holds no data.

- One `SecretStore` instance per data directory and process: its `RLock` serializes reads and writes. Every write holds `secrets.lock` (an OS-owned `msvcrt`/`fcntl` lock released when a process ends; re-entrant within one instance; 30 s timeout raises `SecretStoreError` with nothing changed) from its re-read to its write, so the server, the CLI and an update's verification start never lose each other's changes.
- OS acquire/release uses `core/utils/file_lock.py`; no sentinel is written before locking byte 0 beyond EOF, avoiding a race with another first writer (`test_concurrent_writers_keep_every_entry`).

## Test isolation

Use `KeyFileProtection(directories=...)` or the isolated test home. `tests/conftest.py` clears `XDG_CONFIG_HOME` and `VBOT_SECRET_KEY_FILE`. On Windows the default store uses real DPAPI. Patch `core.secrets.store.CREDENTIAL_NAMES_IGNORE_CASE` for case-folding tests (`tests/core/storage/test_storage_credentials.py`).

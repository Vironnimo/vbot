# Credential RPCs

The `secrets.list|set|unset` RPCs (`server/rpc/secret_methods.py`) that manage the `credentials` section of the Secret Store by name. The value rule they share with every other surface is in `../secrets.md` -> Credential RPCs.

Use `CREDENTIAL_NAME_PATTERN` in `core/secrets/store.py` (Storage's `ENV_KEY_PATTERN`) for RPC, CLI and imported credential names. `ENTRY_NAME_PATTERN` also permits OAuth token ids, so it is too broad. `credential_name_key` folds to uppercase on Windows. When several spellings coexist, `fold_credential_names` prefers the all-uppercase spelling, otherwise the first sorted spelling.

`secret_methods.py` serializes them with the Provider key and Settings mutations (`_settings_mutation_lock`). Log only the credential name and effective source. Omit Provider Account suffixes (`../secrets.md` -> Conventions).

- `secrets.list {}` -> `{state, reason, credentials: [{name, configured, source, damaged}]}`: every stored name (`entry_names`, damaged ones included). `configured` is whether the Runtime resolves a non-blank value; `source` is `process_environment`, `data_dir` or `null` (Runtime precedence, `runtime.md`).
- `secrets.set {name, value}` -> `{name, configured, source, changed}`; `secrets.unset {name}` -> `{name, configured, source, removed}`. On Windows both act on every case spelling of the name. A change reloads the Runtime credentials and publishes `resource_changed` for `data_store` and `providers`. A retry after a failed live update finishes publication even when the stored value already matches. A process-environment value outlives `unset` (`source` stays `process_environment`).
- `name` must match `ENV_KEY_PATTERN` and be at most 200 characters; `value` must be a non-empty single line. A refusal is `invalid_request` and never repeats the given name (it may be a pasted value); an unavailable store or failed write maps to `domain_error`. Recheck storage after a publication error (`../secrets.md` -> Conventions). See `tests/server/rpc/test_secret_methods.py` for input refusal and non-disclosure.
- Clients: the `vbot data-store secrets` commands (`cli/data-store.md`) and Settings -> Secrets -> Credentials (`webui/settings.md` -> Credentials).

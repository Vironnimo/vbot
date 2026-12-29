# Runtime: service properties

Non-obvious members of the started Runtime's service surface. Read before using or changing one of them. Access rules (when a property raises, `extensions`, `chat_runs`, `config`): `runtime.md` -> Service properties.

## Members

- `provider_credentials` - the central resolver behind `has_provider_credentials`/`get_provider_credentials`. `resolve_environment_credential(key)` returns the secret value (process environment first, then the Secret Store) or an empty string and tracks the key for shell filtering. `environment_credential_source(key)` reports provenance without the value. The data-directory fallback, Account lookup, invalidation and catalog refresh compare base names by the Secret Store's platform rule (`secrets.md`, `credential_name_key`). Web Search, Web Fetch, Extensions and Channels share the fallback, so live reloads reach them all. Confined shells withhold `environment_credential_names()` (`tools/shell.md` -> Environment layers).
- `tools` - `analyze_image` registers but Chat gates its Model-facing visibility on route capability plus ImageService availability. Channel Tool registration follows enabled Channel platforms (`runtime/hot-reload.md`).
- `file_read_state` - the shared read stamps and mutation locks behind read, the edit Tools and chat `@`-mention snapshots.
- `build` - the `BuildIdentity` of the running code (`core/utils/version.py`: version, source commit, and release or branch), resolved once at startup because a checkout's HEAD moves on while the process keeps running its startup code. A packaged version reads its `release.json` (`cli/application.md`); a Git checkout, Worktree included, its HEAD files without running Git, where a detached HEAD counts as a release only when the tag `v<version>` points at it. The System Prompt's `{vbot_version}` and `settings.get` `general.build` read it.
- `computers` - the shared `ComputerRegistry` for Computer discovery, Session-policy resolution and native capability requests (`computers.md`).

## Provider facade

`_provider_access.py` binds the Runtime facade to the active graph and resolves Agent wire and Reasoning diagnostics through Chat's Model selection.

`prepare_provider_http(ConnectionRef)` is the worker-safe Runtime entry for binding credentials and HTTP pools to one Account. The reference pairs the Provider id with the compositional Connection id (`core/providers/accounts.py`, `providers/connections.md`). `ProviderRuntime` owns credential and token binding, Adapter selection and construction, Debug and local Context injection, Reasoning descriptions, pools, refresh, staging and reachability. Check `providers/request-policy.md` -> HTTP, retry, and streaming for transport invalidation and shutdown, `providers/catalog-discovery.md` for refresh policy.

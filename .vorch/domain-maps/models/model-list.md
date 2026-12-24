# Model list by usage

Read this reference when changing Model list projections, usage order or preferred Connections (`server/rpc/model_methods.py`).

## Why

An Agent told to "use deepseek flash" finds that Model at several Providers, and a bare `<provider>/<model-id>` resolves to the first usable allowed Connection of the Provider (`core/chat/model_resolution.py::_first_usable_connection_id`), which can be a pay-per-request API key while the user works through a subscription Connection. Ordering by the user's own use and pinning the user's Connection lets the Agent pick the route the user uses without asking (user requirement 2026-10-30). The user chose the counting basis: Chat requests of the user's own conversations, not Sub-Agent Sessions, Extensions or Task Models.

## Contract

- `model.list {sort: "usage"}` reads `StatisticsService.model_route_usage_async(since=now - 30 days)` (`statistics.md` -> Interfaces): completed `chat` requests of origins `user`, `channel` and `automation` per Model and serving Connection, counted from the whole UTC hour containing `since`. Chat records the serving Connection since 2026-10-30 (`usage.md` -> Interfaces); older requests count for their Model with `connection_id` `""` and pin nothing.
- Groups, each otherwise in name order (Provider id, Model id): `used` (requests in the window, most first), `provider_used` (no requests, but its Provider had some), `other`. Account-qualified requests count toward their serving Connection. Each Model gets `usage {group, calls, routes?}`, where `routes` lists short Connection ids with their request counts, most first, and only Connections that were recorded.
- Chat records the request origin at dispatch. The Usage import fills missing origins from the exact retained Session and its own Run before purge. Proven origin survives purge, Session moves and index rebuilds. Requests with unknown origin remain in Usage totals and are excluded from ranking.
- `preferred_id` is `<id>::<connection>` for the Connection with the most requests for this Model among its usable allowed Connections, else the Provider's most-used such Connection (summed over all its Models), when that differs from the bare resolution; otherwise it equals `id`.
- The response adds `sort: "usage"` and `usage_days`. When Statistics cannot be read (busy, failed), the list stays in name order with `sort: "name"` and `usage_unavailable: true`, and the failure is logged; Model listing never fails because of Statistics.
- The default `sort: "name"` orders Models by Provider id and Model id. The WebUI and TUI use that order.
- The default route is the bare Connection for name order, the one selected by `preferred_id` for usage order and the requested usable pin for `model.get`. A media or minimum-context filter checks that route first. A filter never changes the preferred Connection or routes a request.
- The CLI opts into `model.list {include_connection_matches: true}` for minimum-context, input, capability and task filters. A match on the default route keeps the single Model row. Only a miss can produce separate rows for every other usable, allowed Connection matching all filters together, in Provider order. These rows add `matched_id` (an explicit `<provider>/<model-id>::<connection>` even for the bare route) and `connection_label`. Use `matched_id` before `preferred_id` and `id` to select the displayed match. The effective window, capabilities, wire profiles, reachability and available Accounts describe that Connection. The Model id, Connection allowlist, preference and Usage stay Model-wide. The flag is RPC-only and defaults to false.
- `context_window` stays the Model-wide catalog fact. `effective_context_window` uses the offered Connection's own catalog window, with local Settings and the served-window overlay for local Models. Unknown remote windows stay unknown and fail a minimum. Other Connections report any different value under `wire_profiles[connection].effective_context_window`, including an explicit `null`. The WebUI checks suitability separately for each selectable Connection. Learned rejection limits remain separate in the detail response.
- `vbot model list` sends `sort: "usage"` unless `--sort name` is given. Usage headings count distinct Models. Alternative rows label their totals as `model requests` and explain the explicit Connection pin on each page that contains one. Text and JSON pagination count individual rows (`cli/model_management.py`).

## Compact accessor projection

Both `model.list` projections and `model.get` include `zdr: true` only on explicit Provider confirmation for that Model (`providers/connections.md` -> Configuration model). Absence makes no statement about retention. This reports the loaded catalog and Provider declaration, without changing routing or certifying a Session, fallback or past request.

`model.list` and `model.get` keep the Settings read lease while querying and projecting the catalog on `model-access` workers. They retry the projection if a background catalog publication overtakes it. Each read checks Connection Settings once and uses the live resolver's individual checks if that read fails. The usage counts are read and grouped before acquiring the lease so route selection and filtering share the same preference.

`model.list {compact: true}` serves the WebUI pickers. Capability filters and Connection eligibility still evaluate the full facts. This projection leaves supported parameters, JSON mode and output modalities to `model.get`. An omitted effective context window equals the advertised window, an omitted `local` means false, and absent sampling recommendations and verification dates mean none. With usage order, omitted `usage` means zero calls and omitted `preferred_id` selects the bare id. Default list replies, including CLI JSON and Extension Services, carry the complete list fields.

Both list projections and `model.get` report canonical Thinking effort levels the route sends differently from the saved preference. `capabilities.effort_map` describes the bare or selected route (omitted when empty). A different Connection supplies its own replacement under `wire_profiles[connection].effort_map`, including an empty map. The RPC uses `describe_profile_reasoning` so mappings such as a minimum level for `none` agree with Provider requests. No level is inferred from a toggle or token budget.

## Favorites

Adding a new favorite appends it. Setting an existing favorite again keeps its position; removing one keeps the remaining ids in their saved order.

Favorite Models are the user's own, kept as Model ids in the `model_favorites` setting (public path `models.favorites`), so they follow the user across windows and Devices and cover every Connection of a Model. An id that left the catalog stays stored and counts again when the Model returns. `model.favorites` reads them; `model.set_favorite {model, favorite}` changes one id under the settings mutation lock, because two windows that saved their whole list would lose each other's change. Picker behavior: `webui/shared-controls.md` (`test_model_favorites_change_one_id_at_a_time_and_reach_other_windows`).

Tests: `tests/server/rpc/test_model_methods.py::test_model_list_sorted_by_usage_puts_used_models_and_their_connections_first`, `tests/core/statistics/test_statistics_accounting.py::test_model_route_usage_counts_completed_chat_requests_of_own_conversations`, `tests/cli/test_cli_model.py::test_model_list_groups_models_by_usage`.

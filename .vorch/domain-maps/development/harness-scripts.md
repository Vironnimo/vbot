# Development: harness scripts

For usage see `.vorch/PROJECT.md` -> Development, `scripts/README-worktree.md` and `scripts/README-perf.md`.

## Ownership

Worktree creation and listing stay in `scripts/worktree.py`; merge landing, rollback and repair belong to `_worktree_merge.py`, and service shutdown, data ownership and checkout cleanup to `_worktree_removal.py`. Both use an explicit `WorktreeContext` (`_worktree_context.py`) for repository and executing-checkout identity, subprocesses and port locking; helpers never import entrypoint globals. Port and merge locks use `core/utils/file_lock.py` for OS acquire/release; Worktree tooling keeps waits, holder records and repair leases. The push check uses the same private-checkout cleanup owner. Safety and recovery protocols remain documented in `scripts/README-worktree.md`.

`scripts/test-env.py` resolves one server target for the whole command, delegates server lifecycle to `cli.server_management`, and owns the local fake Provider process. It shares the loopback bind probe in `_worktree_ports.py`. Process identity and cleanup rules are in `scripts/README-worktree.md`.

Load-scenario defaults, validation and result serialization belong to `scripts/perf_load_suite/config.py`; `runner.py` owns orchestration. Tool lab replay keeps recorded-history decoding in `_replay_evidence.py`, Session path identity and rewriting in `_replay_paths.py`, and forward simulation in `_replay_history.py`.

Tool lab reads a Session database copy in read-only mode. `sessions.py` uses the declaring entry's sequence from the fork point onward for both call counts and replay candidates. Replay simulates the visible inherited prefix, including materialized Side Chat entries, only to reconstruct file state (`sessions/lineage.md`).

`scripts/probe_provider_tool_call.py` rejects empty or unknown case selections for `tool_tolerance` and `recall_workflow` before any Model call. Under `scripts/provider_probe/`, `workflow_tolerance.py` selects one case or `all` from the chosen Tool's catalog, including Cron, whose summary retains the full rows. The single-Tool probes using a standard ToolContext share dispatch in `common.py`. The probe chooses the allowed Tool independently of the name returned by the Model. `workflow_recall.py` accepts `all` (workflow tasks), `matrix` (invocation checks) or comma-separated ids across both catalogs. One unknown id invalidates the entire list.

The exact reasoning replay probe binds Adapter, Model, effort and sampling in `_reasoning_probe_wire.ReplayTarget`, which owns payload rendering and sending with common request settings. Scenario histories and replay-policy experiments stay in `probe_reasoning_replay_exact.py`; the Responses roundtrip keeps its fixed high effort and omitted temperature.

Smaller Worktree helpers: `_worktree_args.py` (command grammar), `_worktree_lock.py` (merge locks and the repair-window keeper), `_worktree_ports.py` (server and fake-Provider port pairs), `_worktree_records.py` (marker values and read-only Git status), `_worktree_seed.py` (seeds a new checkout's ignored dependencies from another checkout). `scripts/tool_lab/_lab_runtime.py` builds the throwaway Runtime the Tool lab inspects; `probe_terminal_snapshot_modes.py` checks that terminal snapshots re-emit the alternate screen and terminal modes.

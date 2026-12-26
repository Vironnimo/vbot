# Model Usage: owned-group totals

The transactionally maintained totals of one Extension owner group and their change feed (`core/usage/_execution_totals.py`). Read before changing them or their Extension host exposure.

## Totals and changes

`execution_totals(owner_name, group_id, run_ids=None)` reads settled requests for one owner/group, optionally exact Run ids, through an owner/group/Run index. It returns `calls`, `input_tokens`, `output_tokens`, `cost_usd`, `unreported_calls` and `unpriced_calls`; partial known costs remain visible, all-unpriced nonempty selections return null cost. It excludes in-flight requests, keeps failed/cancelled consumption, and sums stored USD snapshots in integer nano-USD without repricing. Whole-group reads use `usage_execution_totals`, maintained in the source mutation's transaction by additive triggers; exact Run selections retain the indexed call query. The named `owned_execution_totals` migration seeds existing groups once. Enrichment can decrease a sum; the projection subtracts the old settled contribution before adding the new one and preserves integer nano-USD. Triggers also cover history imports, restart interruption and older application writers. The canonical call ledger remains authoritative.

`execution_changes(owner_name, after=0, *, ledger_id=None, limit=1000)` pages only changed group snapshots through the owner/revision index. Each group retains one current revision, so repeated calls do not add another journal. A different continuity token resets to zero; a final page returns its transactional high watermark. The registration-bound Extension host exposes only its caller's groups (`extensions/host.md` -> Temporary execution groups).
